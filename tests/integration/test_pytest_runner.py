import tempfile
from xml.etree import ElementTree  # nosec B405

import pytest

pytestmark = pytest.mark.black_box


@pytest.mark.parametrize(("filename", "contents"), [
    pytest.param(
        "conftest.py",
        'def pytest_collection_modifyitems(items):\n'
        '    items[:] = [item for item in items if "app_tests" in item.path.parts]\n',
        id="parent-conftest",
    ),
    pytest.param("pytest.ini", "[pytest]\naddopts = --collect-only\n", id="parent-pytest-ini"),
])
def test_pytest_runner_ignores_parent_project_configuration(tmp_path, cli, monkeypatch, filename, contents):
    project = tmp_path / "optics_project"
    project.mkdir()
    (project / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (project / "test_cases.csv").write_text("test_case,test_step\nCheckout,Calculate\n", encoding="utf-8")
    (project / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )

    pytest_workspace = tmp_path / "pytest_workspace"
    pytest_workspace.mkdir()
    (pytest_workspace / filename).write_text(contents, encoding="utf-8")
    monkeypatch.chdir(pytest_workspace)
    monkeypatch.setattr(tempfile, "tempdir", str(pytest_workspace))

    result = cli("execute", str(project), "--runner", "pytest", "--output", "none")

    assert result.returncode == 0, result.stderr
    report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
    assert report.find(".//testcase[@name='Checkout'][@status='PASS']") is not None
