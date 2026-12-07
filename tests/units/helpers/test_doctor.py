from __future__ import annotations

import json
import os

import pytest

from optics_framework.common.logging_config import logging_manager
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


class TestJsonReport:
    def _diagnosis(self, *rows, blocking=()):
        return doctor.Diagnosis([("Core", list(rows))], list(blocking), any(row.status == "fail" for row in rows))

    def test_the_report_holds_every_row_of_every_section(self):
        rows = (doctor.Check("python", "ok", "3.12.1"), doctor.Check("config: driver", "fail", "no driver enabled", "Enable one."))
        report = json.loads(doctor.report_json(self._diagnosis(*rows, blocking=["Install appium."])))

        assert report == {
            "ready": False,
            "failed": True,
            "blocking": ["Install appium."],
            "sections": [{"title": "Core", "checks": [
                {"name": "python", "status": "ok", "detail": "3.12.1", "hint": ""},
                {"name": "config: driver", "status": "fail", "detail": "no driver enabled", "hint": "Enable one."},
            ]}],
        }

    def test_a_warning_about_the_project_stays_out_of_the_json_document(self, monkeypatch, tmp_path, capsys):
        console_handler = logging_manager.internal_console_handler
        monkeypatch.setattr(console_handler, "console", console_handler.console)
        (tmp_path / "config.yaml").write_text("driver_sources:\n  - playwright:\n      enabled: true\n", encoding="utf-8")
        for name in ("a_modules.csv", "b_modules.csv"):
            (tmp_path / name).write_text("module_name,module_step,param_1\nLogin,Sleep,1\n", encoding="utf-8")

        doctor.run_doctor(str(tmp_path), as_json=True)

        printed = capsys.readouterr()
        assert json.loads(printed.out)["sections"]
        assert "Duplicate modules key 'Login'" in printed.err

    @pytest.mark.parametrize(("check", "status"), [(False, 0), (True, 1)])
    def test_check_still_sets_the_exit_status_with_json(self, monkeypatch, capsys, check, status):
        monkeypatch.setattr(doctor, "diagnose", lambda folder=None: self._diagnosis(doctor.Check("config: driver", "fail", "no driver")))

        assert doctor.run_doctor(check=check, as_json=True) == status
        assert json.loads(capsys.readouterr().out)["failed"] is True
