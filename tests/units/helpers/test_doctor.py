from __future__ import annotations

import os

import pytest
import yaml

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

ON = {"enabled": True}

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

    @pytest.mark.parametrize(("config", "row", "problem"), [
        ({"driver_sources": [{"playwrite": ON}], "elements_sources": [{"playwright_find_element": ON}]}, "config: driver",
         "E0501: driver_sources: no driver is named 'playwrite'. Did you mean 'playwright'?"),
        ({"driver_sources": [{"playwright": ON}], "elements_sources": [{"playwright_find_elemnt": ON}]}, "config: playwright element source",
         "E0501: elements_sources: no element source is named 'playwright_find_elemnt'. Did you mean 'playwright_find_element'?"),
        ({"devices": {"web": {"driver_sources": [{"playwrite": ON}], "elements_sources": [{"playwright_find_element": ON}]}}}, "config: file",
         "E0501: devices.web.driver_sources: no driver is named 'playwrite'. Did you mean 'playwright'?"),
        ({"driver_sources": [], "elements_sources": [{"playwright_find_elemnt": ON}]}, "config: element source",
         "E0501: elements_sources: no element source is named 'playwright_find_elemnt'. Did you mean 'playwright_find_element'?"),
    ], ids=["driver", "element source", "devices block", "element source with no driver"])
    def test_an_engine_that_does_not_exist_fails_the_check(self, tmp_path, capsys, config, row, problem):
        folder = _write_config(tmp_path, raw=yaml.safe_dump(config))
        exit_code = doctor.run_doctor(folder, check=True)
        rows = {shown.name: shown for shown in doctor.validate_project(folder)}
        assert (exit_code, rows[row].status, "config: project" in rows) == (1, "fail", False)
        assert rows[row].detail.startswith(problem)
        shown = next(line for line in capsys.readouterr().out.splitlines() if f"❌ {row}" in line)
        assert "E0501: " in shown
