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

    @pytest.mark.parametrize(("extra", "row", "status", "detail", "runnable"), [
        ("devices: {PH1: {driver_sources: [{appium: {enabled: true}}], values: {pin: 1234}}}", "config: file", "fail",
         "devices.PH1.values.pin: put the value in quotes", False),
        ("devices: [pixel, iphone]", "config: devices", "info", "not a devices block", True),
        ("name: []", "config: file", "fail", "name: Input should be a valid string (got [])", False),
        ("save_captures: []", "config: file", "fail", "save_captures: Input should be a valid boolean (got [])", False),
        ("name: {first: s3cret}", "config: file", "fail",
         "name: Input should be a valid string (got a map with 1 key)", False),
        ("extra: {$from: 123}", "config: file", "fail", "so a run uses the default settings", False),
        ("include: smoke", "config: file", "fail", "include: Input should be a valid list", False),
        ("123: metadata", "config: file", "fail", "123: put the key in quotes", False),
        ("devices: [pixel, iphone]\nname: []", "config: devices", "info", "not a devices block", False),
    ], ids=["a devices block that the config refuses", "a devices key of the project's own",
            "a name that is not a string", "a save_captures that is not a boolean",
            "a name that holds more than its kind and size may show", "a $from that is not text", "an include that is not a list",
            "a key that YAML reads as a number", "a devices key of the project's own, in a config the run refuses"])
    def test_the_config_is_checked_as_the_run_reads_it(self, tmp_path, extra, row, status, detail, runnable):
        raw = project_config.render_project_config(IOS_ANSWERS) + extra + "\n"
        rows = {shown.name: shown for shown in doctor.validate_project(_write_config(tmp_path, raw=raw))}
        assert (rows[row].status, detail in rows[row].detail) == (status, True)
        assert ("config: project" in rows) is runnable

    @pytest.mark.parametrize(("extra", "detail"), [
        ("name: []", "settings/tablet.yaml: name: Input should be a valid string (got [])"),
        ("name: ${OPTICS_TEST_UNSET_NAME}", "OPTICS_TEST_UNSET_NAME"),
        ("log_level: DEBUG", "settings/tablet.yaml: 'log_level' is written on line"),
        ("name: [", None),
        ("extra: {$from: 123}", None),
        ("devices: {$from: ./devices.json, 123: {driver_sources: []}}", None),
        ("name: Tablet", None),
    ], ids=["a value the config refuses", "a variable that is not set", "a key written twice",
            "YAML that a run skips", "a $from that a run skips", "a device key that a run skips", "a config that a run reads"])
    def test_a_second_config_that_stops_the_run_is_named(self, tmp_path, extra, detail):
        folder = _write_config(tmp_path)
        os.makedirs(os.path.join(folder, "settings"))
        with open(os.path.join(folder, "devices.json"), "w", encoding="utf-8") as fh:
            fh.write('{"PH1": {"driver_sources": []}}')
        with open(os.path.join(folder, "settings", "tablet.yaml"), "w", encoding="utf-8") as fh:
            fh.write(project_config.render_project_config(IOS_ANSWERS) + extra + "\n")
        rows = doctor.validate_project(folder)
        failed = [row.detail for row in rows if row.status == "fail"]
        assert (len(failed), detail is None or detail in failed[0]) == (0 if detail is None else 1, True)
        assert ("config: project" in {row.name for row in rows}) is (detail is None)
