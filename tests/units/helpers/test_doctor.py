from __future__ import annotations

import base64
import json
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


PACKAGE = "org.optics.checkout"
PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAF"
    "gAI/TYtWAAAAAElFTkSuQmCC"
)
FAKE_ADB = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["FAKE_ADB_DIR"])
state = json.loads((root / "state.json").read_text())
args = sys.argv[1:]
if args == ["devices", "-l"]:
    print("List of devices attached")
    print(state["devices"])
elif args == ["devices"]:
    print("List of devices attached")
    if state.get("device_name"):
        print(f"{state['device_name']}\\tdevice")
elif args == ["-d", "get-serialno"]:
    if not state.get("usb_serial"):
        sys.exit(1)
    print(state["usb_serial"])
elif args[-3:] == ["exec-out", "screencap", "-p"]:
    sys.stdout.buffer.write((root / "screen.png").read_bytes())
elif len(args) >= 5 and args[2] == "shell" and args[3] == "-T":
    if args[4].startswith("trap"):
        sys.stdout.buffer.write((root / "packets").read_bytes())
    else:
        print(state["clock"])
        print("12345678-1234-1234-1234-123456789abc")
        print(state["user"])
        for line in state.get("packages", []):
            print(line)
else:
    sys.exit(1)
"""


def _fake_phone(tmp_path, monkeypatch, **overrides):
    tool = tmp_path / "adb"
    tool.write_text(FAKE_ADB)
    tool.chmod(0o755)
    (tmp_path / "screen.png").write_bytes(base64.b64decode(PNG_1X1))
    (tmp_path / "packets").touch()
    state = {
        "devices": "PHONE1 device usb:3-4 transport_id:7",
        "device_name": "PHONE1",
        "usb_serial": "PHONE1",
        "clock": "1800000000.100000000",
        "user": "0",
        "packages": [
            f"package:{PACKAGE} uid:10123",
            "package:org.optics.other uid:10124",
            "package:/data/app/checkout/base.apk",
        ],
    } | overrides
    (tmp_path / "state.json").write_text(json.dumps(state))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_ADB_DIR", str(tmp_path))


def _usb_rows(tmp_path, monkeypatch, caps, **state):
    _fake_phone(tmp_path, monkeypatch, **state)
    return {
        row.name: row
        for row in doctor.check_usb_screen(caps, {"platform": "android", "frame": {"width": 1, "height": 1}})
    }


def test_usb_logs_doctor_accepts_a_pinned_uid_scoped_package(tmp_path, monkeypatch):
    rows = _usb_rows(tmp_path, monkeypatch, {"serial": "PHONE1", "log_package": PACKAGE})
    assert rows["usb screenshot"].status == "ok"
    assert rows["usb logs"].status == "ok"
    assert PACKAGE in rows["usb logs"].detail


@pytest.mark.parametrize(("packages", "expected"), [
    (["package:org.optics.other uid:10124"], "installed package"),
    ([f"package:{PACKAGE} uid:10123", "package:org.optics.other uid:10123",
      "package:/data/app/checkout/base.apk"], "own Android app UID"),
], ids=["missing package", "shared uid"])
def test_usb_logs_doctor_rejects_a_bad_log_package(tmp_path, monkeypatch, packages, expected):
    rows = _usb_rows(
        tmp_path, monkeypatch, {"serial": "PHONE1", "log_package": PACKAGE}, packages=packages,
    )
    assert rows["usb screenshot"].status == "ok"
    assert rows["usb logs"].status == "fail"
    assert expected in rows["usb logs"].detail


def test_usb_logs_doctor_rejects_a_non_usb_transport(tmp_path, monkeypatch):
    rows = _usb_rows(
        tmp_path, monkeypatch, {"serial": "PHONE1"},
        devices="PHONE1 device product:phone model:phone transport_id:7", usb_serial=None,
    )
    assert rows["usb screenshot"].status == "ok"
    assert rows["usb logs"].status == "fail"
    assert "USB transport" in rows["usb logs"].detail
