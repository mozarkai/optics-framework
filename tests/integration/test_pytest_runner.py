import tempfile
from xml.etree import ElementTree  # nosec B405

import pytest

pytestmark = pytest.mark.black_box


def test_pytest_runner_ignores_test_selection_in_a_parent_conftest(tmp_path, cli, monkeypatch):
    project = tmp_path / "optics_project"
    project.mkdir()
    (project / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (project / "test_cases.csv").write_text("test_case,test_step\nCheckout,Calculate\n", encoding="utf-8")
    (project / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )

    pytest_workspace = tmp_path / "pytest_workspace"
    pytest_workspace.mkdir()
    (pytest_workspace / "conftest.py").write_text(
        'def pytest_collection_modifyitems(items):\n'
        '    items[:] = [item for item in items if "app_tests" in item.path.parts]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(pytest_workspace)
    monkeypatch.setattr(tempfile, "tempdir", str(pytest_workspace))

    result = cli("execute", str(project), "--runner", "pytest", "--output", "none")

    assert result.returncode == 0, result.stderr
    report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
    assert report.find(".//testcase[@name='Checkout'][@status='PASS']") is not None

def test_pytest_runner_accepts_case_names_that_are_not_python_identifiers(tmp_path, cli):
    project = tmp_path / "optics_project"
    project.mkdir()
    names = ["Checkout m²", "Checkout m³", "Checkout", "東京"]
    (project / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    (project / "test_cases.csv").write_text(
        "test_case,test_step\n" + "".join(f"{name},Calculate\n" for name in names), encoding="utf-8",
    )
    (project / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nCalculate,Evaluate,${total},1 + 1\n", encoding="utf-8",
    )

    result = cli("execute", str(project), "--runner", "pytest", "--output", "none")

    assert result.returncode == 0, result.stderr
    report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
    for name in names:
        assert report.find(f".//testcase[@name='{name}'][@status='PASS']") is not None
