"""Repeated runs retain individual reports and identify observed mixed outcomes."""
import json

import pytest

from optics_framework.helper.repeat_runs import analyze_reports


def _write_report(path, status, step):
    path.write_text(
        f'<testsuite><testcase kind="test" name="Checkout" status="{status}">'
        f'<kw name="Cart"><kw name="Click" status="{step}"/></kw></testcase></testsuite>',
        encoding="utf-8",
    )


def test_mixed_outcomes_identify_first_differing_step(tmp_path):
    passed = tmp_path / "pass.xml"
    failed = tmp_path / "fail.xml"
    skipped = tmp_path / "skip.xml"
    _write_report(passed, "PASS", "PASS")
    _write_report(failed, "FAIL", "FAIL")
    _write_report(skipped, "NOT_RUN", "NOT_RUN")
    row, = analyze_reports([passed, failed, skipped])
    assert row["flaky"] is True
    assert (row["passed"], row["failed"], row["incomplete"]) == (1, 1, 1)
    assert row["first_divergence"]["keyword"] == "Click"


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
