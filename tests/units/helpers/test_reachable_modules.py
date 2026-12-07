"""Pre-flight checks follow only the modules a step can run: a driver for UI keywords, one device for --repeat meetings."""
import csv
from pathlib import Path

import pytest

from optics_framework.common.models import ElementData
from optics_framework.helper.device_pool import run_pool
from optics_framework.helper.execute import project_uses_keywords, run_project

_MEETING = frozenset({"wait_for_devices"})


def _elements(values: dict[str, list[str]]) -> ElementData:
    elements = ElementData()
    for name, held in values.items():
        for value in held:
            elements.add_element(name, value)
    return elements


@pytest.mark.parametrize(
    ("steps", "values", "reaches"),
    [
        pytest.param([("Audit", [])], {}, True, id="module step"),
        pytest.param([("Execute Module", ["module_name=Audit"])], {}, True, id="execute module named"),
        pytest.param([("Execute Module", ["${next}"])], {"next": ["Audit"]}, True, id="execute module ${var}"),
        pytest.param([("Execute Module", ["${call}"])], {"call": ["module_name=Audit"]}, True,
                     id="execute module ${var} holding name=value"),
        pytest.param([("Execute Module", ["module_name=${next}"])], {"next": ["Body", "Audit"]}, True,
                     id="execute module later fallback value"),
        pytest.param([("Run Loop", ["Audit", "2"])], {}, True, id="run loop target"),
        pytest.param([("Run Loop", ["target=Audit"])], {}, True, id="run loop named target"),
        pytest.param([("Condition", ["!Audit", "Body"])], {}, True, id="condition module"),
        pytest.param([("Condition", ["!${check}", "Body"])], {"check": ["Audit"]}, True, id="condition ${var} module"),
        pytest.param([("Condition", ["1 == 1", "${branch}"])], {"branch": ["Audit"]}, True, id="condition ${var} target"),
        pytest.param([("Condition", ["${ok}", "Body", "Audit"])], {}, True, id="condition else target"),
        pytest.param([("Invoke API", ["my_api", "event_name=Audit"])], {}, False, id="named param"),
        pytest.param([("Enter Text", ["#box", "Audit"])], {}, False, id="text param"),
        pytest.param([("Run Loop", ["Body", "${item}", "Audit"])], {}, False, id="run loop iterable"),
        pytest.param([("Run Loop", ["Body", "${item}", "a|b"])], {"item": ["target=Audit"]}, False,
                     id="run loop raw loop variable"),
        pytest.param([("Condition", ["${mode} == 'Audit'", "Body"])], {}, False, id="condition expression"),
        pytest.param([("Sleep", ["0"])], {}, False, id="keyword over same-named module"),
        pytest.param([("Execute Module", ["Loop"])], {}, False, id="cycle"),
    ],
)
def test_a_keyword_is_reached_only_through_a_module_a_step_runs(steps, values, reaches):
    modules = {
        "Entry": steps,
        "Body": [("Evaluate", ["${x}", "1"])],
        "Loop": [("Execute Module", ["Entry"])],
        "Audit": [("Wait For Devices", ["sync", "5"])],
        "Sleep": [("Wait For Devices", ["sync", "5"])],
    }
    assert project_uses_keywords({"Case": ["Entry"]}, modules, _MEETING, _elements(values)) is reaches


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def _write_project(folder: Path, config: str, entry: list[str], module: list[str], elements: list[list[str]]) -> str:
    (folder / "config.yaml").write_text(config, encoding="utf-8")
    _write_csv(folder / "cases.csv", ["test_case", "test_step"], [["Case", "Entry"]])
    _write_csv(folder / "modules.csv", ["module_name", "module_step", "param_1", "param_2", "param_3"], [
        ["Entry", *entry], ["Body", "Evaluate", "${x}", "1", ""], module,
    ])
    if elements:
        _write_csv(folder / "elements.csv", ["Element_Name", "Element_ID"], elements)
    return str(folder)


_NO_DRIVER = "driver_sources:\n  - selenium:\n      enabled: false\nelements_sources: []\n"


@pytest.mark.parametrize(
    ("entry", "elements", "refused"),
    [
        pytest.param(["Execute Module", "${ui}", ""], [["ui", "TapUi"]], True, id="a module a step runs"),
        pytest.param(["Run Loop", "Body", "${item}", "TapUi"], [], False, id="a loop value that names a module"),
    ],
)
def test_a_suite_without_a_driver_stops_only_when_a_step_reaches_a_ui_keyword(tmp_path, capsys, entry, elements, refused):
    folder = _write_project(tmp_path, _NO_DRIVER, entry, ["TapUi", "Press Element", "#btn", ""], elements)

    if refused:
        with pytest.raises(SystemExit) as stopped:
            run_project(folder, use_printer=False)
        assert (stopped.value.code, "No driver enabled" in capsys.readouterr().err) == (1, True)
    else:
        assert run_project(folder, use_printer=False) is True


_POOL = """\
driver_sources:
  - appium:
      enabled: false
devices:
  PH1:
    driver_sources:
      - playwright: {enabled: true}
    values:
      meet: Audit
  PH2:
    driver_sources:
      - playwright: {enabled: true}
"""


@pytest.mark.parametrize("entry", [
    pytest.param(["Execute Module", "Audit", ""], id="a module the step names"),
    pytest.param(["Execute Module", "${meet}", ""], id="a module one device's values name"),
])
def test_repeat_on_devices_refuses_a_suite_that_reaches_a_meeting(tmp_path, capsys, entry):
    folder = _write_project(tmp_path, _POOL, entry, ["Audit", "Wait For Devices", "sync", "5"], [["meet", "Body"]])

    with pytest.raises(SystemExit) as stopped:
        run_pool(folder, ["PH1", "PH2"], repeat=2, use_printer=False)

    assert (stopped.value.code, "--repeat splits attempts across devices" in capsys.readouterr().err) == (1, True)
