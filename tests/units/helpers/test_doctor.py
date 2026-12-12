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

    def test_a_config_like_file_is_found_below_the_project_folder(self, tmp_path):
        folder = _write_config(tmp_path)
        os.remove(os.path.join(folder, "config.yaml"))
        nested = os.path.join(folder, "settings")
        os.makedirs(nested, exist_ok=True)
        with open(os.path.join(nested, "optics.yaml"), "w", encoding="utf-8") as fh:
            fh.write(project_config.render_project_config(IOS_ANSWERS))
        assert [row for row in doctor.validate_project(folder) if row.status == "fail"] == []

    def test_doctor_reports_on_the_same_file_a_run_reads_when_a_project_holds_two(self, tmp_path):
        """The point of #2007: the two commands must not disagree about which file is the config."""
        from optics_framework.helper.execute import _find_files_with_config_path

        folder = _write_config(tmp_path)
        nested = os.path.join(folder, "sub")
        os.makedirs(nested, exist_ok=True)
        with open(os.path.join(nested, "zz_other.yaml"), "w", encoding="utf-8") as fh:
            fh.write(project_config.render_project_config(IOS_ANSWERS))
        *_, run_reads = _find_files_with_config_path(folder)
        assert doctor._resolve_config_path(folder) == run_reads

    def test_a_yaml_that_is_not_a_config_is_not_mistaken_for_one(self, tmp_path):
        folder = str(tmp_path / "data_only")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "test_data.yaml"), "w", encoding="utf-8") as fh:
            fh.write("rows:\n  - name: alice\n  - name: bob\n")
        (row,) = [r for r in doctor.validate_project(folder) if r.status == "fail"]
        assert row.name == "config: file"
