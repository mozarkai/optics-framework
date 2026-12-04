from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
from importlib.metadata import PackageNotFoundError

import pytest
from rich.console import Console

from optics_framework.common.error import Code, OpticsError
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


def _open_test_socket(sock_path: str, listening: bool) -> socket.socket | None:
    """Bind and listen on a Unix socket or touch a stale placeholder file."""
    if not listening:
        with open(sock_path, "w", encoding="utf-8"):
            pass
        return None
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    return srv


@pytest.mark.usefixtures("machine")
class TestLinuxDisplayCheck:
    @pytest.mark.parametrize(
        ("config_yaml", "expect_warn", "expect_headless_hint"),
        [
            (
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {browser: chromium}}\n",
                True,
                True,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {browser: chromium, headless: true}}\n",
                False,
                False,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {app: my-electron-app}}\n",
                True,
                False,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {app: my-electron-app, headless: true}}\n",
                True,
                False,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: true, headless: true}\n",
                True,
                True,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: true, url: 'http://127.0.0.1:9222'}\n",
                False,
                False,
            ),
            (
                "driver_sources:\n  - playwright: {enabled: 'false'}\n",
                False,
                False,
            ),
        ],
        ids=[
            "headed",
            "headless-cap",
            "electron",
            "electron-even-if-headless",
            "headless-top-ignored",
            "remote-url",
            "disabled-str",
        ],
    )
    def test_run_doctor_linux_display_report(self, tmp_path, monkeypatch, config_yaml, expect_warn, expect_headless_hint):
        folder = _write_config(
            tmp_path,
            raw=config_yaml + "elements_sources:\n  - playwright_find_element: {enabled: true}\n",
        )
        electron_bin = tmp_path / "demo" / "my-electron-app"
        electron_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        electron_bin.chmod(0o755)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.setattr(doctor, "_linux_display_available", lambda _env=None, _backend=None: False)
        _, out = _render(monkeypatch, doctor.run_doctor, folder)
        if not expect_warn:
            assert "display (Linux)" not in out
            return
        assert "display (Linux)" in out
        assert "no X11/Wayland display reachable on Linux" in out
        closing = out.split("Before your first real run:")[1]
        assert "xvfb-run" in closing
        assert ("headless: true" in closing) is expect_headless_hint

    def test_bare_run_doctor_checks_cwd_for_linux_display(self, tmp_path, monkeypatch):
        folder = _write_config(
            tmp_path,
            raw=(
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {browser: chromium}}\n"
                "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
            ),
        )
        monkeypatch.chdir(folder)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.setattr(doctor, "_linux_display_available", lambda _env=None, _backend=None: False)
        _, out = _render(monkeypatch, doctor.run_doctor)
        assert "display (Linux)" in out
        assert "no X11/Wayland display reachable on Linux" in out
        closing = out.split("Before your first real run:")[1]
        assert "headless: true" in closing
        assert "xvfb-run" in closing

    @pytest.mark.parametrize(
        ("args_yaml", "wayland_ok", "x11_ok", "expect_warn"),
        [
            ("['--ozone-platform=x11']", True, False, True),
            ("['--ozone-platform=x11']", False, True, False),
            ("['--ozone-platform', 'wayland']", False, True, True),
            ("['--ozone-platform', 'wayland']", True, False, False),
            ("[]", True, False, False),
        ],
        ids=["force-x11-only-wayland", "force-x11-ok", "force-wayland-only-x11", "force-wayland-ok", "auto-wayland"],
    )
    def test_electron_ozone_platform_selects_expected_backend(
        self, tmp_path, monkeypatch, args_yaml, wayland_ok, x11_ok, expect_warn
    ):
        folder = _write_config(
            tmp_path,
            raw=(
                "driver_sources:\n"
                f"  - playwright: {{enabled: true, capabilities: {{app: my-electron-app, args: {args_yaml}}}}}\n"
                "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
            ),
        )
        electron_bin = tmp_path / "demo" / "my-electron-app"
        electron_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        electron_bin.chmod(0o755)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.setattr(doctor, "_wayland_reachable", lambda _env=os.environ: wayland_ok)
        monkeypatch.setattr(doctor, "_x11_reachable", lambda _env=os.environ: x11_ok)
        _, out = _render(monkeypatch, doctor.run_doctor, folder)
        assert ("no X11/Wayland display reachable on Linux" in out) is expect_warn

    @pytest.mark.parametrize(
        ("inherited_display", "env_display", "reachable_display", "expect_warn"),
        [
            (None, ":99", ":99", False),
            (":0", ":99", ":0", True),
        ],
        ids=["override-reachable", "override-unreachable"],
    )
    def test_electron_env_override_controls_display_check(
        self, tmp_path, monkeypatch, inherited_display, env_display, reachable_display, expect_warn
    ):
        folder = _write_config(
            tmp_path,
            raw=(
                "driver_sources:\n"
                f"  - playwright: {{enabled: true, capabilities: {{app: my-electron-app, env: {{DISPLAY: '{env_display}'}}}}}}\n"
                "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
            ),
        )
        electron_bin = tmp_path / "demo" / "my-electron-app"
        electron_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        electron_bin.chmod(0o755)
        if inherited_display is None:
            monkeypatch.delenv("DISPLAY", raising=False)
        else:
            monkeypatch.setenv("DISPLAY", inherited_display)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.setattr(doctor, "_wayland_reachable", lambda _env=os.environ: False)
        monkeypatch.setattr(doctor, "_x11_reachable", lambda env=os.environ: env.get("DISPLAY") == reachable_display)
        _, out = _render(monkeypatch, doctor.run_doctor, folder)
        assert ("no X11/Wayland display reachable on Linux" in out) is expect_warn

    @pytest.mark.parametrize(
        ("mode", "listening", "expect_warn"),
        [
            ("x11", True, False),
            ("x11", False, True),
            ("wayland-abs-dir", True, False),
            ("wayland-default-unset", True, False),
            ("wayland-rel-dir", True, True),
            ("wayland-abs-display", True, False),
            ("wayland-abs-dir", False, True),
        ],
        ids=[
            "x11-listening",
            "x11-stale",
            "wayland-listening",
            "wayland-default-unset",
            "wayland-relative-runtime-dir",
            "wayland-abs-display",
            "wayland-stale",
        ],
    )
    def test_real_socket_display_probes_via_run_doctor(
        self, tmp_path, monkeypatch, mode, listening, expect_warn
    ):
        folder = _write_config(
            tmp_path,
            raw=(
                "driver_sources:\n  - playwright: {enabled: true, capabilities: {browser: chromium}}\n"
                "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
            ),
        )
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        if listening and not hasattr(socket, "AF_UNIX"):
            pytest.skip("AF_UNIX sockets are unavailable on this host")

        sock_name = {"x11": "X0", "wayland-abs-display": "wayland-1"}.get(mode, "wayland-0")
        with tempfile.TemporaryDirectory(prefix="w-") as sock_dir:
            sock_path = os.path.join(sock_dir, sock_name)
            srv = _open_test_socket(sock_path, listening)
            with contextlib.closing(srv) if srv is not None else contextlib.nullcontext():
                if mode == "x11":
                    monkeypatch.setattr(doctor, "_X11_SOCKET_DIR", sock_dir)
                    monkeypatch.setenv("DISPLAY", ":0")
                elif mode == "wayland-rel-dir":
                    monkeypatch.chdir(sock_dir)
                    monkeypatch.setenv("XDG_RUNTIME_DIR", ".")
                    monkeypatch.setenv("WAYLAND_DISPLAY", sock_name)
                elif mode == "wayland-abs-display":
                    monkeypatch.setenv("WAYLAND_DISPLAY", sock_path)
                else:
                    monkeypatch.setenv("XDG_RUNTIME_DIR", sock_dir)
                    if mode == "wayland-abs-dir":
                        monkeypatch.setenv("WAYLAND_DISPLAY", sock_name)
                _, out = _render(monkeypatch, doctor.run_doctor, folder)
        assert ("no X11/Wayland display reachable on Linux" in out) is expect_warn
        assert ("✅ display (Linux)" in out) is (not expect_warn)

    @pytest.mark.parametrize(
        ("config", "boom", "expect_headless"),
        [
            ({"capabilities": {"browser": "chromium"}}, RuntimeError("Missing X server or $DISPLAY"), True),
            (
                {"capabilities": {"app": "my-electron-app"}},
                OpticsError(Code.E0102, "Electron exited: Missing X server or $DISPLAY"),
                False,
            ),
        ],
        ids=["browser", "electron"],
    )
    def test_playwright_launch_missing_display_sets_e0102_own_hint(self, monkeypatch, config, boom, expect_headless):
        pytest.importorskip("playwright")
        from optics_framework.engines.drivers.playwright import Playwright

        pw = Playwright(config=config)

        async def _fail_start():
            raise boom

        monkeypatch.setattr(pw, "_start_browser", _fail_start)
        with pytest.raises(OpticsError) as exc:
            pw.launch_app()
        assert exc.value.code == Code.E0102
        assert exc.value.own_hint is not None
        assert "xvfb-run" in exc.value.own_hint
        assert ("headless: true" in exc.value.own_hint) is expect_headless
