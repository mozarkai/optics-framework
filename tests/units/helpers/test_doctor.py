from __future__ import annotations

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


@pytest.mark.parametrize(("settings", "download", "status", "detail"), [
    ([{"capabilities": {"headless": True}}], "chromium_headless_shell-456", "ok", "Chromium headless shell download found"),
    ([{"headless": True}], "chromium_headless_shell-456", "warn", "Chromium build is not downloaded"),
    ([{"capabilities": {"headless": True}}], "chromium_headless_shell-455", "warn", "Chromium build is not downloaded"),
    ([{"capabilities": {"headless": True}}], "chromium-123", "ok", "Chromium download found"),
    ([{"capabilities": {"headless": False}}], "chromium_headless_shell-456",
     "warn", "Chromium build is not downloaded"),
    ([{"capabilities": {"headless": True, "channel": "chromium"}}], "chromium_headless_shell-456",
     "warn", "Chromium build is not downloaded"),
    ([{"capabilities": {"headless": True}}, {"capabilities": {"headless": False}}],
     "chromium_headless_shell-456", "warn", "Chromium build is not downloaded"),
    ([{"capabilities": {"headless": True}}, {"url": "ws://grid.test/playwright"}],
     "chromium_headless_shell-456", "ok", "Chromium headless shell download found"),
], ids=["shell only", "ignored top-level headless", "stale shell", "full Chromium", "headed",
        "explicit channel", "mixed devices", "headless and remote"])
def test_doctor_checks_the_chromium_build_the_project_can_use(tmp_path, monkeypatch, settings, download, status, detail):
    playwright = pytest.importorskip("playwright")
    package = tmp_path / "playwright"
    manifest = package / "driver" / "package" / "browsers.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"browsers": [
        {"name": "chromium", "revision": "123"},
        {"name": "chromium-headless-shell", "revision": "456"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(playwright, "__file__", str(package / "__init__.py"))
    cache = tmp_path / "browsers"
    (cache / download).mkdir(parents=True)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    stacks = [{"driver_sources": [{"playwright": {"enabled": True, **entry}}]} for entry in settings]
    project = {"elements_sources": [{"playwright_find_element": {"enabled": True}}]}
    if len(stacks) == 1:
        project.update(stacks[0])
    else:
        project["devices"] = dict(zip(("LOCAL", "OTHER"), stacks, strict=True))
    folder = _write_config(tmp_path, raw=json.dumps(project))

    report = doctor.diagnose(folder)
    row = next(row for row in dict(report.sections)["Web"] if row.name == "playwright browser")

    assert row.status == status
    assert detail in row.detail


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
