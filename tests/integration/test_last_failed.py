"""A previous failure selects exact regular cases, preserving the baseline report."""
from xml.etree import ElementTree  # nosec B405

import pytest


@pytest.mark.black_box
def test_last_failed_keeps_wrappers_and_ignores_passing_cases(tmp_path, cli):
    (tmp_path / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\nSuite Setup,Calculate\nCheckout*,Calculate\nCheckoutOther,Calculate\nSuite Teardown,Calculate\n",
        encoding="utf-8",
    )
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )
    directory = tmp_path / "execution_output"
    directory.mkdir()
    report = directory / "junit_output.xml"
    previous = '<testsuite><testcase name="Checkout*" kind="test" status="FAIL"/>' \
               '<testcase name="CheckoutOther" kind="test" status="PASS"/></testsuite>'
    report.write_text(previous, encoding="utf-8")
    result = cli("execute", str(tmp_path), "--last-failed", "--output", "none")
    assert result.returncode == 0, result.stderr
    names = {case.get("name") for case in ElementTree.parse(report).iter("testcase")}
    assert names == {"Suite Setup", "Checkout*", "Suite Teardown"}
    archives = list(directory.glob("junit_previous_*.xml"))
    assert len(archives) == 1
    assert archives[0].read_text(encoding="utf-8") == previous


def _project(folder, names):
    (folder / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (folder / "test_cases.csv").write_text(
        "test_case,test_step\n" + "".join(f"{name},Calculate\n" for name in names), encoding="utf-8",
    )
    (folder / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )
    directory = folder / "execution_output"
    directory.mkdir()
    return directory / "junit_output.xml"


@pytest.mark.black_box
def test_last_failed_intersects_selection_and_keeps_regular_detection_name(tmp_path, cli):
    report = _project(tmp_path, ["A", "B", "on-screen-error-detection"])
    report.write_text(
        '<testsuite>' + ''.join(f'<testcase name="{name}" kind="test" status="FAIL"/>'
                                for name in ["A", "B", "on-screen-error-detection"]) + '</testsuite>', encoding="utf-8",
    )
    result = cli("execute", str(tmp_path), "--last-failed", "--include", "A", "on-screen-error-detection", "--output", "none")
    assert result.returncode == 0, result.stderr
    assert {case.get("name") for case in ElementTree.parse(report).iter("testcase")} == {"A", "on-screen-error-detection"}


def test_invalid_previous_report_returns_false_without_overwriting(tmp_path):
    from optics_framework.helper.execute import run_project

    report = _project(tmp_path, ["A"])
    assert run_project(str(tmp_path), use_printer=False, last_failed=True) is False
    report.write_text("invalid XML", encoding="utf-8")
    assert run_project(str(tmp_path), use_printer=False, last_failed=True) is False
    assert report.read_text(encoding="utf-8") == "invalid XML"


@pytest.mark.black_box
def test_ambiguous_sanitized_names_are_not_rerun(tmp_path, cli):
    report = _project(tmp_path, ["Checkout\x07Card", "Checkout\ufffdCard"])
    previous = '<testsuite><testcase name="Checkout\ufffdCard" kind="test" status="FAIL"/></testsuite>'
    report.write_text(previous, encoding="utf-8")
    result = cli("execute", str(tmp_path), "--last-failed", "--output", "none")
    assert result.returncode != 0
    assert report.read_text(encoding="utf-8") == previous


def test_empty_output_directory_uses_writer_fallback(tmp_path, monkeypatch):
    from optics_framework.helper.execute import run_project

    _project(tmp_path, ["A"])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        'driver_sources: []\nelements_sources: []\nexecution_output_path: ""\n', encoding="utf-8",
    )
    directory = tmp_path / "logs"
    directory.mkdir()
    report = directory / "junit_output.xml"
    report.write_text('<testsuite><testcase name="A" kind="test" status="FAIL"/></testsuite>', encoding="utf-8")
    assert run_project(str(tmp_path), use_printer=False, last_failed=True)
    assert ElementTree.parse(report).find(".//testcase[@name='A'][@status='PASS']") is not None


@pytest.mark.black_box
@pytest.mark.parametrize("options", [("--repeat", "2"), ("--on", "phone")])
def test_last_failed_refuses_unsupported_run_modes(tmp_path, cli, options):
    report = _project(tmp_path, ["A"])
    previous = '<testsuite><testcase name="A" kind="test" status="FAIL"/></testsuite>'
    report.write_text(previous, encoding="utf-8")
    result = cli("execute", str(tmp_path), "--last-failed", *options)
    assert result.returncode != 0
    assert "--last-failed cannot be combined" in result.stderr
    assert report.read_text(encoding="utf-8") == previous
