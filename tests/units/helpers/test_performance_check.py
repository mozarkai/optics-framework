"""Timing budgets fail only when a limit is exceeded, not when it is met."""
import json

import pytest

from optics_framework.helper.performance_check import budget_violations, read_durations


def test_budget_boundaries_and_regression():
    key = ("Shop", "Checkout")
    current = {key: 12.0}
    baseline = {key: 10.0}
    assert budget_violations(current, 12, 12, baseline, 20) == []
    violations = budget_violations(current, 11, 11, baseline, 19)
    assert {item["type"] for item in violations} == {"case_duration", "suite_duration", "regression"}


def test_cli_fails_on_exceeded_budget(tmp_path, cli):
    report = tmp_path / "report.xml"
    report.write_text('<testsuite><testcase name="Checkout" time="12"/></testsuite>', encoding="utf-8")
    result = cli("perf-check", str(report), "--max-case-seconds", "10")
    assert result.returncode == 1
    assert json.loads(result.stdout)["violations"][0]["name"] == "Checkout"


@pytest.mark.parametrize("time", ["nan", "inf", "-1"])
def test_invalid_duration_is_refused(tmp_path, time):
    report = tmp_path / "report.xml"
    report.write_text(f'<testsuite><testcase name="A" time="{time}"/></testsuite>', encoding="utf-8")
    import argparse

    with pytest.raises(argparse.ArgumentTypeError, match="nonnegative"):
        read_durations(report)
