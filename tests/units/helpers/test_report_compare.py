"""Report comparison preserves missing tests and distinguishes regressions."""
import json

import pytest

from optics_framework.helper.report_compare import read_cases


def test_compare_reports(tmp_path, cli):
    before = tmp_path / "before.xml"
    after = tmp_path / "after.xml"
    before.write_text('<testsuite><testcase name="A" time="1"/><testcase name="B"/></testsuite>', encoding="utf-8")
    after.write_text('<testsuite><testcase name="A" time="2"><failure/></testcase>'
                     '<testcase name="C"/></testsuite>', encoding="utf-8")
    result = cli("compare", str(before), str(after), "--fail-on-regression")
    assert result.returncode == 1
    rows = json.loads(result.stdout)
    assert [(r["name"], r["before"], r["after"]) for r in rows] == [
        ("A", "PASS", "FAIL"), ("B", "PASS", None), ("C", None, "PASS"),
    ]
    assert rows[0]["before_seconds"] == 1
    assert rows[0]["after_seconds"] == 2


def test_duplicate_identity_is_rejected(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text('<testsuite><testcase name="A"/><testcase name="A"/></testsuite>', encoding="utf-8")
    with pytest.raises(ValueError, match="ambiguous"):
        read_cases(report)


def test_dtd_is_rejected(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text('<!DOCTYPE testsuite [<!ENTITY secret SYSTEM "file:///etc/passwd">]>'
                      '<testsuite><testcase name="A">&secret;</testcase></testsuite>', encoding="utf-8")
    with pytest.raises(ValueError, match="DTD"):
        read_cases(report)


def test_native_and_standard_failure_have_same_status(tmp_path):
    native = tmp_path / "native.xml"
    standard = tmp_path / "standard.xml"
    native.write_text('<testsuite><testcase name="A" status="FAIL"/></testsuite>', encoding="utf-8")
    standard.write_text('<testsuite><testcase name="A"><failure/></testcase></testsuite>', encoding="utf-8")
    assert read_cases(native) == read_cases(standard)
