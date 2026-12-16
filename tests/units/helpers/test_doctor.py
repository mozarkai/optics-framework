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


APPIUM_CONFIG = """\
elements_sources:
  - appium_find_element: {{enabled: true}}
driver_sources:
  - appium:
      enabled: true
      url: 'http://127.0.0.1:4723'
      capabilities: {{{caps}}}
"""
CHROME = "platformName: Android, deviceName: pixel, browserName: Chrome"
RECREATE_OFF = ("warn", "recreateChromeDriverSessions: true turns capture_responses off: Wait For Response fails")
SELENIUM_CONFIG = """\
elements_sources:
  - selenium_find_element: {{enabled: true}}
driver_sources:
  - selenium:
      enabled: true
      url: 'http://127.0.0.1:4444'
      capabilities: {{browserName: chrome{caps}}}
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

    @pytest.mark.parametrize(("caps", "expected"), [
        (CHROME + ", capture_responses: 'true'",
         ("fail", "capture_responses must be true or false: the session does not start")),
        (CHROME + ", capture_responses: true, recreateChromeDriverSessions: true", RECREATE_OFF),
        (CHROME + ", capture_responses: true, 'appium:recreateChromeDriverSessions': true", RECREATE_OFF),
        (CHROME + ", capture_responses: true, 'appium:options': {recreateChromeDriverSessions: true}", RECREATE_OFF),
        ("platformName: iOS, deviceName: iphone, bundleId: com.example.app, capture_responses: true",
         ("warn", "capture_responses: true does nothing on iOS: Wait For Response needs Android")),
        ("PlatformName: iOS, deviceName: iphone, bundleId: com.example.app, capture_responses: true",
         ("warn", "capture_responses: true does nothing on iOS: Wait For Response needs Android")),
        (CHROME + ", capture_responses: true, recreateChromeDriverSessions: false", ("ok", "required settings present")),
    ], ids=["a value that is not a boolean", "recreateChromeDriverSessions", "appium:recreateChromeDriverSessions",
            "recreateChromeDriverSessions in appium:options", "an iOS session", "an iOS session named in another letter case",
            "an Android Chrome session that captures"])
    def test_the_appium_settings_row_names_a_capture_responses_that_cannot_work(self, tmp_path, caps, expected):
        row = {row.name: row for row in doctor.validate_project(_write_config(tmp_path, raw=APPIUM_CONFIG.format(caps=caps)))}[
            "config: appium settings"]
        status, detail = expected
        assert (row.status, detail in row.detail) == (status, True)

    @pytest.mark.parametrize("driver", ["appium", "selenium"])
    def test_doctor_names_capabilities_that_are_not_a_mapping_and_keeps_its_report(self, tmp_path, monkeypatch, driver):
        monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")
        raw = APPIUM_CONFIG.format(caps="").replace("capabilities: {}", "capabilities: [chrome]").replace("appium", driver)
        # The whole doctor: its machine checks read the capabilities too, before the project's rows.
        rows = {row.name: row for _, section in doctor.diagnose(_write_config(tmp_path, raw=raw)).sections for row in section}
        row = rows[f"config: {driver} settings"]
        assert (row.status, "capabilities must be a mapping" in row.detail) == ("fail", True)

    @pytest.mark.parametrize(("caps", "status", "detail"), [
        (", capture_responses: 'true'", "fail", "capture_responses must be true or false: the session does not start"),
        (", capture_responses: true", "ok", "required settings present"),
        ("", "ok", "required settings present"),
    ], ids=["a value that is not a boolean", "capture_responses: true", "no capture_responses"])
    def test_the_selenium_settings_row_names_a_capture_responses_that_stops_the_session(self, tmp_path, caps, status, detail):
        row = {row.name: row for row in doctor.validate_project(_write_config(tmp_path, raw=SELENIUM_CONFIG.format(caps=caps)))}[
            "config: selenium settings"]
        assert (row.status, row.detail) == (status, detail)
