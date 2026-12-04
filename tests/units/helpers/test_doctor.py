from __future__ import annotations

import io
import os
import socket
import sys

import pytest
from rich.console import Console

from optics_framework.helper import doctor, project_config
from tests.conftest import set_home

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


def _render(monkeypatch, func, *args, **kwargs):
    """Run a reporting function with a buffered console; returns (result, text)."""
    buf = io.StringIO()
    monkeypatch.setattr(doctor, "_console", Console(file=buf, width=200))
    return func(*args, **kwargs), buf.getvalue()


@pytest.fixture
def no_socket(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("connection refused")
    monkeypatch.setattr(doctor.socket, "create_connection", refuse)


@pytest.fixture
def machine(tools, tmp_path, monkeypatch, no_socket):
    """A machine with no Appium server, no Playwright browser download and no device tools on PATH."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("APPIUM_HOME", str(tmp_path / "appium-home"))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    tools(installed=False)
    return tools


PLAYWRIGHT_CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
{entry}
elements_sources:
  - playwright_find_element:
      enabled: true
"""


HEADED = "      capabilities:\n        headless: false"
ELECTRON = "      capabilities:\n        app: notes"
BROWSER_FIX = "Set headless: true under capabilities"
ELECTRON_FIX = "an Electron app always opens a window"
NO_DISPLAY = {}
WAYLAND = {"XDG_RUNTIME_DIR": "{run}", "WAYLAND_DISPLAY": "wayland-0"}


def _display_row(folder):
    sections = doctor.diagnose(folder).sections
    return next((row for _, rows in sections for row in rows if row.name == "display"), None)


@pytest.fixture
def display_session(tmp_path, monkeypatch):
    """No display, and a Wayland compositor's socket at ``{run}/wayland-0`` that a case may point at."""
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(name, raising=False)
    run = tmp_path / "run"
    run.mkdir()
    compositor = socket.socket(socket.AF_UNIX)
    compositor.bind(str(run / "wayland-0"))
    compositor.listen()
    (run / "wayland-9").touch()  # a socket file nothing listens on
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "empty"))

    def project(entry: str, session: dict) -> str:
        for name, value in session.items():
            monkeypatch.setenv(name, value.format(run=run))
        _write_config(tmp_path, raw=PLAYWRIGHT_CONFIG.format(entry=entry.format(run=run)))
        (tmp_path / "demo" / "notes").touch()  # the packaged Electron binary that app names
        monkeypatch.chdir(tmp_path)
        return "demo"

    with compositor:
        yield project


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can lack a display for a window")
@pytest.mark.usefixtures("machine")
@pytest.mark.parametrize(("entry", "session", "status", "says"), [
    pytest.param(HEADED, NO_DISPLAY, "warn", BROWSER_FIX, id="headed"),
    pytest.param("      capabilities:\n        browser: chromium", NO_DISPLAY, "warn", BROWSER_FIX,
                 id="headless-left-out"),
    pytest.param(HEADED, {"DISPLAY": ":4999"}, "warn", BROWSER_FIX, id="stale-display"),
    pytest.param(HEADED, {"DISPLAY": "localhost:\u00b2"}, "warn", BROWSER_FIX, id="malformed-display"),
    pytest.param(HEADED, {"XDG_RUNTIME_DIR": "{run}", "WAYLAND_DISPLAY": "wayland-9"}, "warn", BROWSER_FIX,
                 id="stale-wayland"),
    pytest.param(HEADED, WAYLAND, "ok", None, id="wayland"),
    # with WAYLAND_DISPLAY unset, Chromium still finds the compositor at wayland-0; set but empty, it does not
    pytest.param(HEADED, {"XDG_RUNTIME_DIR": "{run}"}, "ok", None, id="default-wayland-socket"),
    pytest.param(HEADED, {"XDG_RUNTIME_DIR": "{run}", "WAYLAND_DISPLAY": ""}, "warn", BROWSER_FIX,
                 id="empty-wayland-display"),
    pytest.param("      capabilities:\n        headless: true", NO_DISPLAY, None, None, id="headless"),
    # execute hands the driver only url and capabilities, so a headless: true beside them still opens a window
    pytest.param("      headless: true\n      capabilities:\n        browser: chromium", NO_DISPLAY, "warn",
                 BROWSER_FIX, id="headless-outside-capabilities"),
    pytest.param("      url: ws://127.0.0.1:9222\n" + HEADED, NO_DISPLAY, None, None, id="remote"),
    pytest.param(ELECTRON, NO_DISPLAY, "warn", ELECTRON_FIX, id="electron"),
    # an Electron app uses Wayland only in a Wayland session
    pytest.param(ELECTRON, WAYLAND, "warn", ELECTRON_FIX, id="electron-outside-a-wayland-session"),
    pytest.param(ELECTRON, {**WAYLAND, "XDG_SESSION_TYPE": "wayland"}, "ok", None, id="electron-in-a-wayland-session"),
    # capabilities.args reach the app, and --ozone-platform picks its display whatever the session
    pytest.param(ELECTRON + "\n        args: [--ozone-platform=x11]", {**WAYLAND, "XDG_SESSION_TYPE": "wayland"},
                 "warn", ELECTRON_FIX, id="electron-forced-onto-x11"),
    pytest.param(ELECTRON + "\n        args: [--ozone-platform=wayland]", WAYLAND, "ok", None,
                 id="electron-forced-onto-wayland"),
    # xvfb-run gives X, which an app forced onto Wayland does not use, so the fix starts with the flag
    pytest.param(ELECTRON + "\n        args: [--ozone-platform=wayland]", NO_DISPLAY, "warn",
                 "capabilities.args has --ozone-platform=wayland", id="electron-forced-onto-wayland-without-one"),
    # both keep the app off the display xvfb-run gives, so the fix names both
    pytest.param(ELECTRON + "\n        args: [--ozone-platform=wayland]\n        env: [[DISPLAY, ':4999']]", NO_DISPLAY,
                 "warn", "make it --ozone-platform=x11; and capabilities.env sets DISPLAY=:4999",
                 id="electron-forced-onto-wayland-and-pinned-to-a-display"),
    pytest.param(ELECTRON + "\n        args: [--ozone-platform=headless]", NO_DISPLAY, None, None,
                 id="electron-on-the-headless-platform"),
    pytest.param(ELECTRON + "\n        env:\n          XDG_RUNTIME_DIR: {run}\n          XDG_SESSION_TYPE: wayland",
                 NO_DISPLAY, "ok", None, id="electron-env-has-a-display"),
    # the app's own env wins over a display that answers, so the fix starts there
    pytest.param(ELECTRON + "\n        env: [[WAYLAND_DISPLAY, wayland-9]]", {**WAYLAND, "XDG_SESSION_TYPE": "wayland"},
                 "warn", "capabilities.env sets WAYLAND_DISPLAY=wayland-9, which xvfb-run cannot override",
                 id="electron-env-pins-a-stale-display"),
])
def test_a_window_with_no_display_blocks_the_first_run(display_session, monkeypatch, entry, session, status, says):
    folder = display_session(entry, session)

    row = _display_row(folder)
    code, out = _render(monkeypatch, doctor.run_doctor, folder, check=True)

    assert (row.status if row else None) == status
    assert code == 0
    closing = " ".join(out.partition("Before your first real run:")[2].split())
    if says:
        assert says in closing
        assert "xvfb-run -a optics execute demo" in closing
    else:
        assert "has no display" not in out


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can lack a display for a window")
@pytest.mark.usefixtures("machine")
def test_doctor_with_no_folder_checks_the_project_it_runs_in(display_session, monkeypatch):
    monkeypatch.chdir(display_session(HEADED, NO_DISPLAY))

    row = _display_row(None)
    code, out = _render(monkeypatch, doctor.run_doctor, check=True)

    assert row.status == "warn"
    assert code == 0
    closing = " ".join(out.partition("Before your first real run:")[2].split())
    assert BROWSER_FIX in closing
    assert "xvfb-run -a optics execute ." in closing


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can lack a display for a window")
@pytest.mark.usefixtures("machine")
def test_an_electron_env_that_is_not_names_to_values_fails_the_check(display_session, monkeypatch):
    folder = display_session(ELECTRON + "\n        env: broken", NO_DISPLAY)

    row = _display_row(folder)
    code, out = _render(monkeypatch, doctor.run_doctor, folder, check=True)

    assert row is None
    assert code == 1
    assert "capabilities.env must map names to values" in " ".join(out.split())


@pytest.mark.usefixtures("machine")
@pytest.mark.parametrize("folder", [pytest.param("demo", id="named"), pytest.param(None, id="current-directory")])
@pytest.mark.parametrize(("raw", "says"), [
    pytest.param("driver_sources: 1\n", "driver_sources is not a list of entries", id="section-not-a-list"),
    pytest.param("driver_sources:\n  - playwright:\n      enabled: true\n      capabilities: 5\n",
                 "playwright: capabilities is not a mapping", id="capabilities-not-a-mapping"),
])
def test_a_config_that_execute_cannot_read_fails_the_check(tmp_path, monkeypatch, folder, raw, says):
    _write_config(tmp_path, raw=raw)
    monkeypatch.chdir(tmp_path / "demo" if folder is None else tmp_path)

    code, out = _render(monkeypatch, doctor.run_doctor, folder, check=True)

    assert code == 1
    assert says in " ".join(out.split())
