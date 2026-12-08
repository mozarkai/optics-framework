from __future__ import annotations

import os
import subprocess  # nosec B404
import sys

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

SELENIUM_WITHOUT_CAPABILITIES = """\
driver_sources:
  - selenium: {enabled: true, url: 'http://127.0.0.1:4444/wd/hub'}
elements_sources:
  - selenium_find_element: {enabled: true}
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

    @pytest.mark.parametrize(("config", "reason"), [
        (SELENIUM_WITHOUT_CAPABILITIES, "Selenium capabilities not found in config"),
    ], ids=["selenium without capabilities"])
    def test_check_fails_a_config_that_execute_refuses(self, tmp_path, config, reason):
        folder = _write_config(tmp_path, raw=config)
        for name, text in (("test_cases.csv", "test_case,test_step\nOpen,Open Page\n"),
                           ("modules.csv", "module_name,module_step,param_1\nOpen Page,Launch App,https://example.com\n")):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write(text)

        def optics(*args: str) -> subprocess.CompletedProcess:
            # A wide console keeps the reason on one line of doctor's table.
            return subprocess.run(  # nosec B603
                [sys.executable, "-m", "optics_framework.helper.cli", *args], capture_output=True, text=True,
                timeout=120, check=False, env={**os.environ, "COLUMNS": "200"},
            )

        executed, checked = optics("execute", folder), optics("doctor", folder, "--check")
        assert executed.returncode != 0
        assert reason in executed.stdout + executed.stderr
        assert checked.returncode == 1, checked.stdout
        assert reason in checked.stdout

    def test_selenium_settings_fail_without_capabilities_on_a_machine_without_the_selenium_client(self, tmp_path, monkeypatch):
        """The rule is about config.yaml, so a machine without the client still fails the row, as doctor --check reports config faults."""
        monkeypatch.setitem(sys.modules, "selenium", None)
        rows = {shown.name: shown for shown in doctor.validate_project(_write_config(tmp_path, raw=SELENIUM_WITHOUT_CAPABILITIES))}
        assert rows["config: selenium settings"].status == "fail"
        assert "Selenium capabilities not found in config" in rows["config: selenium settings"].detail
