"""A project file the reader refuses stops every surface with the same error and names the file."""

from __future__ import annotations

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.data_reader import YAMLDataReader
from optics_framework.helper import doctor

_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""

_BAD_STEP = """\
Modules:
  Check Total:
    - Evaluate ${b} "Total: 5" == ${a}
"""

_BAD_YAML = """\
Modules:
  Check Total:
    - Evaluate ${total} 1
   [
"""


def _project(tmp_path, modules: str):
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    (tmp_path / "test_cases" / "cases.yaml").write_text(
        "Test Cases:\n  Checkout:\n    - Check Total\n", encoding="utf-8"
    )
    (tmp_path / "modules" / "suite.yaml").write_text(modules, encoding="utf-8")
    (tmp_path / "elements.csv").write_text("element_name,element_id\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("command", ["execute", "dry_run", "generate", "live"])
@pytest.mark.parametrize(
    "modules, shown",
    [
        (_BAD_STEP, "which YAML reads as a mapping"),
        (_BAD_YAML, "YAML does not parse"),
    ],
    ids=["mapping step", "syntax error"],
)
def test_a_refused_project_file_stops_each_surface_and_names_the_file(cli, tmp_path, command, modules, shown):
    folder = _project(tmp_path, modules)

    result = cli(command, str(folder))

    assert result.returncode == 1
    shown_text = " ".join((result.stdout + result.stderr).replace("│", " ").split())
    if command != "live":
        assert "E0503" in shown_text
    assert "suite.yaml" in shown_text
    assert shown in shown_text
    assert "Unexpected error" not in shown_text
    assert "Traceback" not in shown_text
    if command != "live":
        assert "Cannot start: E0503" in shown_text
    if modules is _BAD_STEP:
        assert "Put the whole step in quotes" in shown_text
    else:
        assert "Fix the YAML syntax" in shown_text


@pytest.mark.parametrize(
    "modules, shown",
    [
        (_BAD_STEP, "which YAML reads as a mapping"),
        (_BAD_YAML, "YAML does not parse"),
    ],
    ids=["mapping step", "syntax error"],
)
def test_doctor_reports_a_broken_module_file_as_a_failing_row(cli, tmp_path, modules, shown):
    folder = _project(tmp_path, modules)

    rows = doctor.validate_project(str(folder))
    result = cli("doctor", str(folder), "--check")

    failed = [row for row in rows if row.name == "project: files" and row.status == "fail"]
    assert failed
    assert "suite.yaml" in failed[0].detail
    assert shown in failed[0].detail
    assert result.returncode == 1
    shown_text = " ".join((result.stdout + result.stderr).replace("│", " ").split())
    assert "suite.yaml" in shown_text
    assert shown in shown_text


def test_doctor_reports_a_module_csv_field_the_reader_refuses(tmp_path):
    folder = _project(tmp_path, "Modules: {}\n")
    (folder / "modules" / "modules.csv").write_text(
        "module_name,module_step\nCheck Total," + ("x" * 131073) + "\n",
        encoding="utf-8",
    )

    rows = doctor.validate_project(str(folder))

    failed = [row for row in rows if row.name == "project: files" and row.status == "fail"]
    assert failed
    assert failed[0].detail


def test_doctor_reports_a_project_file_that_is_not_utf8(tmp_path):
    folder = _project(tmp_path, "Modules: {}\n")
    (folder / "modules" / "suite.yaml").write_bytes(b"Modules: {}\n# \xff\n")

    rows = doctor.validate_project(str(folder))

    failed = [row for row in rows if row.name == "project: files" and row.status == "fail"]
    assert failed
    assert "suite.yaml" in failed[0].detail


def test_doctor_reports_a_yaml_alias_the_loader_refuses(tmp_path):
    folder = _project(tmp_path, "Modules: &x [*x]\n")

    rows = doctor.validate_project(str(folder))

    failed = [row for row in rows if row.name == "project: files" and row.status == "fail"]
    assert failed
    assert "suite.yaml" in failed[0].detail
    assert "alias" in failed[0].detail


def test_a_yaml_file_that_does_not_parse_is_not_read_as_empty(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(_BAD_YAML, encoding="utf-8")
    file_path = str(path)
    reader = YAMLDataReader()

    with pytest.raises(OpticsError) as refused:
        reader.read_file(file_path)

    assert refused.value.code == Code.E0503
    assert "suite.yaml" in refused.value.message
    assert "YAML does not parse" in refused.value.message
    assert refused.value.hint
