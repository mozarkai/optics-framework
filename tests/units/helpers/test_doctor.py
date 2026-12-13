from __future__ import annotations

import os

import pytest

from optics_framework.helper import doctor, project_config

IOS_ANSWERS = {
    "platform": "ios",
    "device_name": "iPhone 15",
    "platform_name": "iOS",
    "bundle_id": "com.example.app",
    "appium_url": "http://127.0.0.1:4723",
    "ocr": False,
    "log_level": "INFO",
}


DEVICES_CONFIG = """\
elements_sources:
  - appium_find_element: {enabled: true}
  - playwright_find_element: {enabled: true}
devices:
  PH1:
    driver_sources:
      - appium:
          enabled: true
          url: 'http://hub-a.test:4444'
          capabilities: {platformName: Android, deviceName: pixel, udid: PIXEL1, appPackage: com.example.app, appActivity: .Main}
  TAB:
    driver_sources:
      - appium:
          enabled: true
          url: 'http://hub-b.test:4723'
          capabilities: {platformName: iOS, deviceName: ipad, udid: IPAD1}
  WEB:
    driver_sources:
      - playwright: {enabled: true, capabilities: {browser: chromium}}
  GRID:
    driver_sources:
      - playwright: {enabled: true, url: 'ws://grid.test/playwright'}
"""


MISSING_SETTINGS = """\
driver_sources:
  - appium:
      enabled: true
      url: 'http://127.0.0.1:4723'
      capabilities: {platformName: Android, udid: ABC123}
elements_sources:
  - appium_find_element: {enabled: true}
"""


def _alias_bomb() -> str:
    """YAML whose aliases expand past the loader's node limit, which a run refuses outright."""
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    for level in range(1, 9):
        lines.append(f"a{level}: &a{level} [" + ", ".join([f"*a{level - 1}"] * 10) + "]")
    return "\n".join(lines) + "\n"


def _write_nested(folder, *parts) -> str:
    """A second, valid config below ``folder``, later in walk order than the project's own."""
    path = os.path.join(folder, *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(project_config.render_project_config(IOS_ANSWERS))
    return path


def _write_config(tmp_path, answers=None, raw=None, name="config.yaml") -> str:
    folder = str(tmp_path / "demo")
    os.makedirs(folder, exist_ok=True)
    text = raw if raw is not None else project_config.render_project_config(answers or IOS_ANSWERS)
    with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
        fh.write(text)
    return folder


class TestValidateProject:
    def test_a_devices_project_gets_the_rows_of_each_device(self, tmp_path):
        rows = {row.name: row.status for row in doctor.validate_project(_write_config(tmp_path, raw=DEVICES_CONFIG))}
        assert rows == {
            "config: file": "ok",
            "PH1: driver": "ok", "PH1: appium element source": "ok", "PH1: appium settings": "ok",
            "TAB: driver": "ok", "TAB: appium element source": "ok", "TAB: appium settings": "fail",
            "WEB: driver": "ok", "WEB: playwright element source": "ok", "WEB: playwright settings": "ok",
            "GRID: driver": "ok", "GRID: playwright element source": "ok", "GRID: playwright settings": "warn",
        }

    @pytest.mark.parametrize(("devices", "row", "status", "detail", "runnable"), [
        ("devices: {PH1: {driver_sources: [{appium: {enabled: true}}], values: {pin: 1234}}}", "config: file", "fail",
         "devices.PH1.values.pin: put the value in quotes", False),
        ("devices: [pixel, iphone]", "config: devices", "info", "not a devices block", True),
    ], ids=["a block that the config refuses", "a devices key of the project's own"])
    def test_a_devices_key_gets_its_own_row(self, tmp_path, devices, row, status, detail, runnable):
        raw = project_config.render_project_config(IOS_ANSWERS) + devices + "\n"
        rows = {shown.name: shown for shown in doctor.validate_project(_write_config(tmp_path, raw=raw))}
        assert (rows[row].status, detail in rows[row].detail) == (status, True)
        assert ("config: project" in rows) is runnable


class TestConfigDiscovery:
    """doctor reports on the config a run reads, not on the name ``config.yaml`` alone."""

    @pytest.mark.parametrize("name", ["config.yaml", "config.yml", "my-settings.yaml"],
                             ids=["conventional yaml", "conventional yml", "a name of its own"])
    def test_a_project_whose_config_a_run_reads_has_no_failing_row(self, tmp_path, name):
        rows = doctor.validate_project(_write_config(tmp_path, name=name))
        assert [row for row in rows if row.status == "fail"] == []

    def test_a_folder_with_no_config_names_both_conventional_files(self, tmp_path):
        folder = str(tmp_path / "empty")
        os.makedirs(folder, exist_ok=True)
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert row.name == "config: file"
        assert "config.yaml or config.yml" in row.detail

    @pytest.mark.parametrize("name", ["config.yaml", "config.yml"])
    def test_a_malformed_conventional_config_is_a_parse_error_not_a_missing_file(self, tmp_path, name):
        folder = _write_config(tmp_path, raw="driver_sources: [\n  bad: : :\n", name=name)
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert row.detail.startswith(f"could not parse {name}:")

    @pytest.mark.parametrize("name", ["config.yaml", "config.yml"])
    def test_an_undecodable_conventional_config_is_a_row_not_a_crash(self, tmp_path, name):
        """Discovery skips the file, so the fallback re-reads it; a decoding failure must still be a row."""
        folder = str(tmp_path / "demo")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(b"a: \xff\n")
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert (row.name, name in row.detail) == ("config: file", True)

    @pytest.mark.parametrize("name", ["config.yaml", "config.yml"])
    def test_a_source_section_that_is_not_a_list_is_a_row_not_a_crash(self, tmp_path, name):
        """A malformed driver_sources reads as no driver enabled rather than raising."""
        rows = doctor.validate_project(_write_config(tmp_path, raw="driver_sources: 1\n", name=name))
        assert any(row.name == "config: driver" and row.status == "fail" for row in rows)

    @pytest.mark.parametrize("raw", [
        "driver_sources: 1\n",
        "driver_sources:\n  - playwright: {enabled: true, capabilities: 1}\n",
        "driver_sources:\n  - appium: {enabled: true, capabilities: [1]}\n",
        "driver_sources:\n  - appium: {enabled: true}\nelements_sources: 3\n",
    ], ids=["driver_sources not a list", "capabilities not a mapping",
            "capabilities a list", "elements_sources not a list"])
    @pytest.mark.parametrize("name", ["config.yaml", "config.yml"])
    def test_a_malformed_config_is_rows_not_a_traceback(self, tmp_path, raw, name):
        """The fallback reports on a file that is not a config, so its shapes reach the row builders unchecked."""
        assert doctor.validate_project(_write_config(tmp_path, raw=raw, name=name))

    def test_a_config_like_file_is_found_below_the_project_folder(self, tmp_path):
        folder = _write_config(tmp_path)
        os.remove(os.path.join(folder, "config.yaml"))
        _write_nested(folder, "settings", "optics.yaml")
        assert [row for row in doctor.validate_project(folder) if row.status == "fail"] == []

    def test_doctor_reports_on_the_same_file_a_run_reads_when_a_project_holds_two(self, tmp_path):
        """The point of #2007: the two commands must not disagree about which file is the config."""
        from optics_framework.helper.execute import _find_files_with_config_path

        folder = _write_config(tmp_path)
        nested = _write_nested(folder, "sub", "zz_other.yaml")
        *_, run_reads = _find_files_with_config_path(folder)
        assert run_reads == nested
        (row,) = [r for r in doctor.validate_project(folder) if r.name == "config: file"]
        assert row.detail == f"{os.path.join('sub', 'zz_other.yaml')} is the file a run reads"

    def test_a_file_a_run_ignores_is_not_called_the_config(self, tmp_path):
        """A conventional file that holds no config is named, but a run uses its defaults instead."""
        folder = _write_config(tmp_path, raw="name: demo\n")
        (row,) = [r for r in doctor.validate_project(folder) if r.name == "config: file"]
        assert row.status == "info"
        assert "does not hold a config" in row.detail

    def test_the_current_folder_check_finds_a_config_of_any_name(self, tmp_path, monkeypatch):
        """`optics doctor` with no folder must not report a project as having no config."""
        monkeypatch.setattr(doctor, "check_core", list)
        monkeypatch.setattr(doctor, "check_engines", list)
        monkeypatch.setattr(doctor, "_machine_sections", lambda stacks: [])

        def project_rows():
            return [rows for title, rows in doctor.diagnose().sections if title == "Project"]

        monkeypatch.chdir(_write_config(tmp_path, name="my-settings.yaml"))
        assert project_rows() == []
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.chdir(empty)
        (rows,) = project_rows()
        assert rows[0].status == "warn"

    def test_the_report_names_the_config_it_read(self, tmp_path):
        """#2007's second ask: the report says which file it checked."""
        folder = _write_config(tmp_path, name="config.yml")
        (row,) = [r for r in doctor.validate_project(folder) if r.name == "config: file"]
        assert (row.status, row.detail) == ("ok", "config.yml is the file a run reads")

    def test_a_repair_hint_names_the_config_that_was_read(self, tmp_path):
        """A project whose config carries a name of its own must not be told to edit config.yaml."""
        folder = _write_config(tmp_path, raw=MISSING_SETTINGS, name="my-settings.yaml")
        hints = [row.hint for row in doctor.validate_project(folder) if row.status in {"warn", "fail"}]
        assert hints, "expected a row that suggests a repair"
        assert all("config.yaml" not in hint for hint in hints)
        assert any("my-settings.yaml" in hint for hint in hints)

    def test_an_undecodable_file_beside_the_config_does_not_stop_the_report(self, tmp_path):
        """A run logs this file and walks on, so doctor reports rows rather than raising."""
        folder = _write_config(tmp_path)
        with open(os.path.join(folder, "notes.yaml"), "wb") as fh:
            fh.write(b"a: \xff\xfe not utf-8\n")
        assert [row for row in doctor.validate_project(folder) if row.status == "fail"] == []

    def test_a_file_the_loader_refuses_is_reported_even_when_a_later_file_is_valid(self, tmp_path):
        """A run aborts on it, so doctor must not walk past it to a valid nested config."""
        folder = _write_config(tmp_path, raw=_alias_bomb())
        _write_nested(folder, "sub", "nested.yaml")
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert row.name == "config: file"
        assert row.detail.startswith("could not parse config.yaml:")

    def test_a_config_a_run_cannot_build_is_walked_past_not_raised(self, tmp_path):
        """A failure that is not an OpticsError is logged and walked past by a run, so doctor still reports rows."""
        raw = project_config.render_project_config(IOS_ANSWERS) + "1: oops\n"
        assert doctor.validate_project(_write_config(tmp_path, raw=raw))

    def test_a_config_a_run_refuses_is_reported_even_when_a_later_file_is_valid(self, tmp_path):
        """Shape alone is not enough: a run stops on this file, so doctor reports it."""
        raw = (project_config.render_project_config(IOS_ANSWERS)
               + "devices: {PH1: {driver_sources: [{appium: {enabled: true}}], values: {pin: 1234}}}\n")
        folder = _write_config(tmp_path, raw=raw)
        _write_nested(folder, "sub", "nested.yaml")
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert (row.name, "devices.PH1.values.pin" in row.detail) == ("config: file", True)
        assert "config.yaml" in row.hint

    def test_a_yaml_that_is_not_a_config_is_not_mistaken_for_one(self, tmp_path):
        folder = str(tmp_path / "data_only")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "test_data.yaml"), "w", encoding="utf-8") as fh:
            fh.write("rows:\n  - name: alice\n  - name: bob\n")
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert row.name == "config: file"
