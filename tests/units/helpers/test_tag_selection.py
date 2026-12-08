"""Tag selection is exercised through public CLI and project entrypoints."""
from xml.etree import ElementTree  # nosec B405

import pytest


@pytest.fixture
def project(tmp_path):
    (tmp_path / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\nSuite Setup,Calculate\nCheckout,Calculate\nRefund,Calculate\nSearch,Calculate\nSuite Teardown,Calculate\n",
        encoding="utf-8",
    )
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )
    (tmp_path / "test_tags.json").write_text(
        '{"Checkout":["smoke"],"Refund":["payment"],"Search":["smoke"]}', encoding="utf-8",
    )
    return tmp_path


@pytest.mark.black_box
@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_tag_selection_intersects_names_and_preserves_wrappers(project, cli, command):
    result = cli(command, str(project), "--tags", "SMOKE", "--exclude", "Search", "--output", "none")
    assert result.returncode == 0, result.stderr
    report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
    assert [case.get("name") for case in report.iter("testcase")] == ["Suite Setup", "Checkout", "Suite Teardown"]


@pytest.mark.black_box
@pytest.mark.parametrize("mapping, tags, reason", [
    ('{"Checkout":["smoke"]}', ["missing"], "Unknown test tags"),
    ('{"Typo":["smoke"]}', ["smoke"], "Unknown regular test case"),
    ('invalid JSON', ["smoke"], "Cannot read test_tags.json"),
])
def test_invalid_tags_fail_public_cli(project, cli, mapping, tags, reason):
    (project / "test_tags.json").write_text(mapping, encoding="utf-8")
    result = cli("execute", str(project), "--tags", *tags, "--output", "none")
    assert result.returncode != 0
    assert reason in result.stdout + result.stderr


def test_invalid_tags_return_false_to_in_process_caller(project):
    from optics_framework.helper.execute import run_project

    assert run_project(str(project), use_printer=False, tags=["missing"]) is False
    assert run_project(str(project), use_printer=False, tags=["smoke"], include=["Refund"]) is False


def test_dry_run_project_uses_tags(project):
    from optics_framework.helper.execute import RunnerArgs, dry_run_project

    assert dry_run_project(RunnerArgs(folder_path=str(project), use_printer=False, tags=["smoke"], exclude=["Search"]))
    report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
    assert [case.get("name") for case in report.iter("testcase")] == ["Suite Setup", "Checkout", "Suite Teardown"]
    assert not dry_run_project(RunnerArgs(folder_path=str(project), use_printer=False, tags=["missing"]))


def test_invalid_pool_tags_fail_before_devices_start(project):
    from optics_framework.helper.device_pool import run_pool

    assert not run_pool(str(project), ["unknown"], tags=["missing"], use_printer=False)
