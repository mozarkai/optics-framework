"""Repeated runs retain individual reports and identify observed mixed outcomes."""
import json
import logging

import pytest

from optics_framework.helper import repeat_runs
from optics_framework.helper.repeat_runs import analyze_reports


def _write_report(path, status, step):
    path.write_text(
        f'<testsuite><testcase kind="test" name="Checkout" status="{status}">'
        f'<kw name="Cart"><kw name="Click" status="{step}"/></kw></testcase></testsuite>',
        encoding="utf-8",
    )


def test_cli_mixed_outcomes_identify_first_differing_step(tmp_path, monkeypatch):
    from pathlib import Path
    from optics_framework.helper.cli import main

    project = tmp_path / "shop"
    project.mkdir()
    statuses = iter(["PASS", "FAIL", "NOT_RUN"])

    def attempt(*args, execution_output_path, **kwargs):
        status = next(statuses)
        _write_report(Path(execution_output_path) / "junit_output.xml", status, status)
        return status == "PASS"

    monkeypatch.setattr(repeat_runs, "run_project", attempt)
    monkeypatch.setattr("sys.argv", ["optics", "execute", str(project), "--repeat", "3", "--output", "none"])
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 1
    directory, = tmp_path.glob("shop.optics-repeat-*")
    summary = json.loads((directory / "flaky.json").read_text(encoding="utf-8"))
    assert [run["passed"] for run in summary["runs"]] == [True, False, False]
    for run, status in zip(summary["runs"], ["PASS", "FAIL", "NOT_RUN"]):
        assert f'status="{status}"' in (directory / run["report"]).read_text(encoding="utf-8")
    row, = summary["cases"]
    assert row["flaky"] is True
    assert (row["passed"], row["failed"], row["incomplete"]) == (1, 1, 1)
    assert row["first_divergence"]["keyword"] == "Click"
    assert row["first_divergence"]["passing_run_statuses"] == ["PASS"]
    assert row["first_divergence"]["failing_run_statuses"] == ["FAIL"]


@pytest.mark.black_box
def test_cli_repeat_preserves_each_report(tmp_path, cli):
    project = tmp_path / "shop"
    project.mkdir()
    (project / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (project / "test_cases.csv").write_text("test_case,test_step\nCheckout,Calculate\n", encoding="utf-8")
    (project / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )
    result = cli("execute", str(project), "--repeat", "2", "--output", "none")
    assert result.returncode == 0, result.stderr
    directory, = tmp_path.glob("shop.optics-repeat-*")
    assert (directory / "run-001" / "junit_output.xml").is_file()
    assert (directory / "run-002" / "junit_output.xml").is_file()
    summary = json.loads((directory / "flaky.json").read_text(encoding="utf-8"))
    assert summary["cases"] == [{
        "name": "Checkout", "passed": 2, "failed": 0, "incomplete": 0,
        "flaky": False, "first_divergence": None,
    }]


def test_regular_case_with_detection_name_is_retained(tmp_path):
    passed = tmp_path / "pass.xml"
    failed = tmp_path / "fail.xml"
    name = "on-screen-error-detection"
    passed.write_text(f'<testsuite><testcase id="regular" kind="test" name="{name}" status="PASS"/>'
                      '</testsuite>', encoding="utf-8")
    failed.write_text(f'<testsuite><testcase id="regular" kind="test" name="{name}" status="FAIL">'
                      '<failure type="Failure"/></testcase>'
                      f'<testcase kind="test" name="{name}" status="FAIL"><failure type="OnScreenError"/>'
                      '</testcase></testsuite>', encoding="utf-8")

    row, = analyze_reports([passed, failed])

    assert row["name"] == name
    assert row["flaky"] is True
    assert (row["passed"], row["failed"], row["incomplete"]) == (1, 1, 0)


def test_attempt_logs_are_isolated_and_caller_handlers_survive(tmp_path, monkeypatch):
    internal = logging.Logger("repeat-internal")
    execution = logging.Logger("repeat-execution")
    monkeypatch.setattr(repeat_runs, "internal_logger", internal)
    monkeypatch.setattr(repeat_runs, "execution_logger", execution)
    caller = logging.NullHandler()
    internal.addHandler(caller)
    first_path = tmp_path / "first.log"
    second_path = tmp_path / "second.log"

    with repeat_runs._attempt_file_handlers():
        first = logging.FileHandler(first_path, encoding="utf-8")
        internal.addHandler(first)
        internal.warning("first run")

    with repeat_runs._attempt_file_handlers():
        second = logging.FileHandler(second_path, encoding="utf-8")
        internal.addHandler(second)
        internal.warning("second run")

    assert first.stream is None
    assert second.stream is None
    assert internal.handlers == [caller]
    assert first_path.read_text(encoding="utf-8").strip() == "first run"
    assert second_path.read_text(encoding="utf-8").strip() == "second run"


def test_attempt_closes_file_handler_on_failure(tmp_path, monkeypatch):
    internal = logging.Logger("repeat-internal")
    execution = logging.Logger("repeat-execution")
    monkeypatch.setattr(repeat_runs, "internal_logger", internal)
    monkeypatch.setattr(repeat_runs, "execution_logger", execution)
    handler = logging.FileHandler(tmp_path / "failure.log", encoding="utf-8")

    def failed_attempt():
        with repeat_runs._attempt_file_handlers():
            execution.addHandler(handler)
            raise RuntimeError("failed attempt")

    with pytest.raises(RuntimeError, match="failed attempt"):
        failed_attempt()
    assert handler.stream is None
    assert execution.handlers == []
