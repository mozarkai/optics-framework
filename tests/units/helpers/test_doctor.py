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


def _write_config(tmp_path, answers=None, raw=None) -> str:
    folder = str(tmp_path / "demo")
    os.makedirs(folder, exist_ok=True)
    text = raw if raw is not None else project_config.render_project_config(answers or IOS_ANSWERS)
    with open(os.path.join(folder, "config.yaml"), "w", encoding="utf-8") as fh:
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

    @pytest.mark.parametrize(("files", "row", "detail"), [
        ({}, None, None),
        ({"smoke/test_cases.csv": "test_case,test_step\nLogin,Open\n"},
         "project: test cases", "[E0503] Test case 'Login' is defined in smoke/test_cases.csv and test_cases.csv."),
        ({"more.yaml": "modules:\n  Open:\n    - Sleep 1\n  Open:\n    - Sleep 2\n"},
         "project: more.yaml", "'Open' is written on line 2 and again on line 4"),
        ({"config.yaml": project_config.render_project_config(IOS_ANSWERS) + "test_cases:\n  Login:\n    - Open\n"},
         "project: test cases", "[E0503] Test case 'Login' is defined in config.yaml and test_cases.csv."),
        ({"notes.yaml": "a: [1, 2\n"}, None, None),
        ({"notes.yaml": "a: " + "[" * 3000 + "0" + "]" * 3000 + "\n"}, None, None),
        ({"more.csv": "module_name,module_step,param_1\nBig,Sleep," + "1" * 200_000 + "\n"},
         "project: modules", "could not read them"),
    ], ids=["runnable", "a test case in two files", "a key written twice in one mapping",
            "a test case in config.yaml and a CSV", "a YAML file a run skips",
            "a YAML file nested too deep to read", "a cell longer than CSV reads"])
    def test_doctor_refuses_the_project_files_a_run_refuses(self, tmp_path, files, row, detail):
        folder = _write_config(tmp_path)
        project = {"test_cases.csv": "test_case,test_step\nLogin,Open\n",
                   "modules.csv": "module_name,module_step,param_1\nOpen,Sleep,1\n", **files}
        for name, text in project.items():
            os.makedirs(os.path.dirname(os.path.join(folder, name)), exist_ok=True)
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write(text)

        failed = {shown.name: shown.detail for shown in doctor.validate_project(folder) if shown.status == "fail"}
        assert {name: detail in shown for name, shown in failed.items()} == ({row: True} if row else {})
        assert doctor.diagnose(folder).failed is bool(row)
