from __future__ import annotations

import io
import json
import os
import socket
import sys
from importlib.metadata import PackageNotFoundError

import pytest
from rich.console import Console

from optics_framework.helper import doctor, project_config
from optics_framework.helper.doctor import Check
from tests.conftest import set_home

# The real header `adb devices` prints. Tests must quote adb verbatim —
# paraphrasing it here is exactly how the header-matching bug slipped through.
ADB_HEADER = "List of devices attached"

ANDROID_ANSWERS = {
    "platform": "android",
    "device_name": "emu-1",
    "platform_name": "Android",
    "app_package": "com.example.app",
    "app_activity": "com.example.MainActivity",
    "appium_url": "http://127.0.0.1:4723",
    "ocr": False,
    "log_level": "INFO",
}

IOS_ANSWERS = {
    "platform": "ios",
    "device_name": "iPhone 15",
    "platform_name": "iOS",
    "bundle_id": "com.example.app",
    "appium_url": "http://127.0.0.1:4723",
    "ocr": False,
    "log_level": "INFO",
}


DESKTOP_CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: 'http://127.0.0.1:4723'
      capabilities:
        platformName: Linux
        automationName: Xa11y
        {app}
elements_sources:
  - appium_find_element:
      enabled: true
"""


def _render(monkeypatch, func, *args, **kwargs):
    """Run a reporting function with a buffered console; returns (result, text)."""
    buf = io.StringIO()
    monkeypatch.setattr(doctor, "_console", Console(file=buf, width=200))
    return func(*args, **kwargs), buf.getvalue()


def _write_config(tmp_path, answers=None, raw=None) -> str:
    folder = str(tmp_path / "demo")
    os.makedirs(folder, exist_ok=True)
    text = raw if raw is not None else project_config.render_project_config(
        answers if answers is not None else ANDROID_ANSWERS)
    with open(os.path.join(folder, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return folder


@pytest.fixture(autouse=True)
def appium_home(tmp_path, monkeypatch):
    home = tmp_path / "appium-home"
    home.mkdir()
    monkeypatch.setenv("APPIUM_HOME", str(home))
    return home


@pytest.fixture
def no_socket(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("connection refused")
    monkeypatch.setattr(doctor.socket, "create_connection", refuse)


@pytest.fixture
def machine(tools, tmp_path, monkeypatch, no_socket):
    """A machine with no Appium server, no Playwright browser download and no device tools on PATH."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    tools(installed=False)
    return tools


class TestCheckMobile:
    @pytest.mark.parametrize(("adb_says", "status", "detail"), [
        (f"{ADB_HEADER}\n\n", "warn", "no devices attached"),
        (f"{ADB_HEADER}\nemulator-5554\tdevice\nR58M\toffline\n", "ok", "1 connected: emulator-5554"),
        ("* daemon not running; starting now at tcp:5037\n", "warn", "unexpected adb output: * daemon not running"),
    ])
    def test_the_devices_adb_lists(self, machine, adb_says, status, detail):
        ran = machine(adb_says)
        row = next(r for r in doctor.check_mobile() if r.name == "adb devices")
        assert (row.status, row.detail[:len(detail)]) == (status, detail)
        assert ran() == ["adb devices"]


@pytest.mark.usefixtures("machine")
class TestCheckWeb:
    def test_uninstalled_packages_warn(self, monkeypatch):
        def not_installed(package):
            raise PackageNotFoundError(package)
        monkeypatch.setattr(doctor, "version", not_installed)
        rows = doctor.check_web()
        assert all(r.status == "warn" for r in rows)
        assert any("optics setup --install playwright" in r.hint for r in rows)

    def test_playwright_without_browser_download_warns(self, monkeypatch):
        monkeypatch.setattr(doctor, "version", lambda _package: "1.49.0")
        pw = next(r for r in doctor.check_web() if r.name == "playwright browser")
        assert pw.status == "warn"
        assert "playwright install chromium" in pw.hint


XA11Y_INSTALL = "appium driver install --source=npm appium-xa11y-driver"


def _install_xa11y(home, listed=True, present=True):
    """Lay out appium-xa11y-driver 0.1.3 under ``home`` the way `appium driver install` does."""
    package = home / "node_modules" / "appium-xa11y-driver"
    if present:
        package.mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({"name": "appium-xa11y-driver", "version": "0.1.3"}))
    if listed:
        manifest = home / "node_modules" / ".cache" / "appium"
        manifest.mkdir(parents=True)
        (manifest / "extensions.yaml").write_text(
            f"drivers:\n  xa11y:\n    pkgName: appium-xa11y-driver\n    version: 0.1.0\n    installPath: '{package}'\n"
            "    automationName: Xa11y\nplugins: {}\nschemaRev: 4\n")


def _xa11y_row(system="Linux"):
    return next(r for r in doctor.check_desktop(system=system) if r.name == "xa11y driver")


class TestCheckDesktop:
    def test_driver_in_node_modules_without_a_manifest_is_ok(self, appium_home, no_socket):
        _install_xa11y(appium_home, listed=False)
        assert _xa11y_row().status == "ok"

    def test_macos_row_is_an_info_mark_outside_the_counts(self, no_socket, monkeypatch):
        monkeypatch.setattr(doctor, "_glyphs", lambda: doctor._EMOJI_GLYPHS)
        _, out = _render(monkeypatch, doctor.print_report, [("Desktop", [Check("xa11y driver", "ok", "found"),
                                                            *doctor.check_desktop(system="Darwin")[2:]])], [])
        assert "ℹ️ macOS permissions" in out
        assert "1 ok, 0 warning(s), 0 failure(s)" in out


class TestValidateProject:
    def test_ios_settings_row_ok_with_bundle_id(self, tmp_path):
        folder = _write_config(tmp_path, answers=IOS_ANSWERS)
        rows = doctor.validate_project(folder)
        settings = next(r for r in rows if r.name == "config: appium settings")
        assert settings.status == "ok"

    @pytest.mark.parametrize("session", ["existingSessionId: s-1", "appium:options: {sessionId: s-1}"])
    def test_desktop_settings_that_attach_to_a_session_only_warn_without_an_app(self, tmp_path, session):
        folder = _write_config(tmp_path, raw=DESKTOP_CONFIG.format(app=session))
        settings = next(r for r in doctor.validate_project(folder) if r.name == "config: appium settings")
        assert settings.status == "warn"
        assert "attaches to session s-1" in settings.detail

    def test_unparseable_yaml_fails(self, tmp_path):
        folder = _write_config(tmp_path, raw="driver_sources: [oops\n")
        rows = doctor.validate_project(folder)
        assert any(r.status == "fail" for r in rows)


@pytest.mark.usefixtures("machine")
class TestRunDoctor:
    def test_environment_gaps_are_warnings(self, monkeypatch):
        code, out = _render(monkeypatch, doctor.run_doctor, check=True)
        assert code == 0
        assert "not found on PATH" in out

    @pytest.mark.parametrize(("check", "code"), [(False, 0), (True, 1)])
    def test_a_project_that_fails_its_checks(self, tmp_path, monkeypatch, check, code):
        folder = _write_config(tmp_path, raw="driver_sources: [oops\n")
        assert _render(monkeypatch, doctor.run_doctor, folder, check=check)[0] == code

    def test_a_missing_xa11y_driver_does_not_block_an_android_project(self, tmp_path, monkeypatch):
        _, out = _render(monkeypatch, doctor.run_doctor, _write_config(tmp_path))
        closing = out.split("Before your first real run:")[1]
        assert "Install Android platform-tools" in closing
        assert XA11Y_INSTALL not in closing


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
def display_session(tmp_path, monkeypatch, request):
    """No display, and a Wayland compositor's socket at ``{run}/wayland-0`` that a case may point at."""
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(name, raising=False)
    run = tmp_path / "run"
    run.mkdir()
    compositor = socket.socket(socket.AF_UNIX)
    compositor.bind(str(run / "wayland-0"))
    compositor.listen()
    request.addfinalizer(compositor.close)
    (run / "wayland-9").touch()  # a socket file nothing listens on
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "empty"))

    def project(entry: str, session: dict) -> str:
        for name, value in session.items():
            monkeypatch.setenv(name, value.format(run=run))
        _write_config(tmp_path, raw=PLAYWRIGHT_CONFIG.format(entry=entry.format(run=run)))
        (tmp_path / "demo" / "notes").touch()  # the packaged Electron binary that app names
        monkeypatch.chdir(tmp_path)
        return "demo"

    return project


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
