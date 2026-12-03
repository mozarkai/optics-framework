import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap

import pytest

from optics_framework.helper import live as live_mod
from optics_framework.helper.live_tui import LiveTUI
from optics_framework.helper.live import LiveController
from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.screen_snapshot import Row, Snapshot

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _project(body: str) -> str:
    """Create a temp project dir containing a config.yaml with ``body``."""
    d = tempfile.mkdtemp(prefix="optics_live_test_")
    with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return d


_PLAYWRIGHT = """
driver_sources:
  - playwright: {enabled: true, capabilities: {browser: chromium}}
elements_sources:
  - playwright_find_element: {enabled: true}
"""


def test_live_imports_without_the_appium_extra():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['appium'] = None; "
            "from optics_framework.helper.live import LiveController",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


class TestComposeConfig:
    def test_missing_config_raises_guidance(self):
        empty = tempfile.mkdtemp(prefix="optics_live_test_")
        with pytest.raises(OpticsError) as exc:
            live_mod._compose_config(empty)
        assert exc.value.code == Code.E0501
        assert "needs a config.yaml" in exc.value.message


    @pytest.mark.parametrize(("extra", "expected"), [("", True), ("ocr_while_waiting: false\n", False)], ids=["omitted", "off"])
    def test_ocr_while_waiting_in_config_yaml_reaches_the_live_session(self, extra, expected):
        assert live_mod._compose_config(_project(_PLAYWRIGHT + extra)).ocr_while_waiting is expected


class TestConfigErrorSurfacing:

    def test_unrelated_malformed_yaml_is_skipped(self):
        # A non-config YAML with a syntax error should NOT abort; the real config still loads.
        d = _project(_PLAYWRIGHT)
        with open(os.path.join(d, "testdata.yaml"), "w", encoding="utf-8") as fh:
            fh.write(": : not valid : :\n")
        cfg = live_mod._compose_config(d)
        assert live_mod._enabled_drivers(cfg) == ["playwright"]

    def test_optics_live_stops_on_a_bad_popup_rule_naming_the_rule_field_and_value(self, capsys):
        d = _project(_PLAYWRIGHT + """
popup_rules:
  - {name: Rate Us, detect: {text_contains: [rate us]}, action: {type: swipe, target: Later}}
""")
        with pytest.raises(SystemExit) as exc:
            live_mod.live_main(d)
        assert exc.value.code == 1
        error = capsys.readouterr().err
        assert "popup_rules['Rate Us'].action.type" in error
        assert "'swipe'" in error


def _shell(driver: str, caps: dict) -> LiveController:
    """A LiveController shell with just enough state for the driver-type helpers."""
    ctrl = LiveController.__new__(LiveController)
    ctrl.config = Config(
        driver_sources=[{driver: DependencyConfig(enabled=True, capabilities=caps)}]
    )
    ctrl.driver_type = ctrl._enabled_driver_name()
    # Mirror the constructor: the target label is computed once at init.
    ctrl.active_target_label = ctrl._get_target_id_from_config()
    return ctrl


class TestDeviceSwitching:
    def test_switch_device_raises_for_non_switchable(self):
        c = _shell("playwright", {"browser": "chromium"})
        with pytest.raises(OpticsError) as exc:
            c.switch_device("anything")
        assert exc.value.code == Code.E0501
        assert "Appium sessions only" in exc.value.message


class _Proc:
    def __init__(self, stdout: str):
        self.stdout = stdout


_ADB_OUT = (
    "List of devices attached\n"
    "emulator-5554\tdevice\n"
    "ABCD1234\tdevice\n"
    "offlinedev\toffline\n"   # not ready -> excluded
    "\n"
)
# idevice_id -l prints one UDID per line; tolerate an optional (USB)/(Network) suffix.
_IDEVICE_OUT = (
    "00008030-001A2D3E1234567A\n"
    "00008101-AABBCCDDEEFF0011 (USB)\n"
    "\n"
)


def _fake_run(adb_out="", ios_out="", missing=()):
    def _run(cmd, **kwargs):
        tool = cmd[0]
        if tool in missing:
            raise FileNotFoundError(tool)
        if cmd[:2] == ["adb", "devices"]:
            return _Proc(adb_out)
        if tool == "idevice_id":
            return _Proc(ios_out)
        return _Proc("")
    return _run


class TestDeviceListing:
    def test_picker_and_monitor_handle_duplicate_ids_and_interrupted_poll(self, monkeypatch):
        ctrl = _shell("appium", {"platformName": "Android", "udid": "shared"})
        manager = SessionManager()
        session_id = manager.create_session(ctrl.config, None, None, None, None)
        ctrl.session = manager.get_session(session_id)
        tui = LiveTUI.__new__(LiveTUI)
        tui.controller = ctrl
        choices = []
        monkeypatch.setattr(tui, "open_overlay", lambda title, items, callback: choices.extend(items))
        listing = _fake_run("List of devices attached\nshared\tdevice\n", "shared\n")

        def timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 10)

        try:
            monkeypatch.setattr(subprocess, "run", listing)
            tui._cmd_device("")
            assert choices == [("shared  (android)  (active)", "android:shared"), ("shared  (ios)", "ios:shared")]
            known = asyncio.run(tui._check_hotplug(None))
            monkeypatch.setattr(subprocess, "run", timeout)
            assert asyncio.run(tui._check_hotplug(known)) == ["shared"]
            monkeypatch.setattr(subprocess, "run", listing)
            assert asyncio.run(tui._check_hotplug(known)) == ["shared"]
            monkeypatch.setattr(subprocess, "run", _fake_run())
            assert asyncio.run(tui._check_hotplug(known)) == []
        finally:
            manager.terminate_session(session_id)

    @pytest.mark.parametrize(
        ("adb_out", "ios_out", "missing", "expected"),
        [
            (_ADB_OUT, _IDEVICE_OUT, (), [
                ("emulator-5554", "android"), ("ABCD1234", "android"),
                ("00008030-001A2D3E1234567A", "ios"), ("00008101-AABBCCDDEEFF0011", "ios"),
            ]),
            ("", _IDEVICE_OUT, ("adb",), [
                ("00008030-001A2D3E1234567A", "ios"), ("00008101-AABBCCDDEEFF0011", "ios"),
            ]),
            ("", "", ("adb", "idevice_id"), []),
        ],
    )
    def test_list_devices(self, monkeypatch, adb_out, ios_out, missing, expected):
        ctrl = _shell("appium", {"platformName": "Android"})
        manager = SessionManager()
        session_id = manager.create_session(ctrl.config, None, None, None, None)
        ctrl.session = manager.get_session(session_id)
        commands = []
        fake_run = _fake_run(adb_out, ios_out, missing)

        def run(cmd, **kwargs):
            commands.append(cmd)
            return fake_run(cmd, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        try:
            assert ctrl.list_devices() == expected
            commands.clear()
            assert ctrl.list_android_devices() == [
                serial for serial, platform in expected if platform == "android"
            ]
            assert commands == [["adb", "devices"]]
        finally:
            manager.terminate_session(session_id)


@pytest.mark.parametrize("camera_enabled", [False, True])
@pytest.mark.parametrize("failure", [None, "startup", "profile"])
def test_device_switch_starts_target_with_its_profile_before_closing_the_old_session(
    tmp_path, monkeypatch, failure, camera_enabled,
):
    appium_webdriver = pytest.importorskip("appium.webdriver")
    from selenium.common.exceptions import WebDriverException

    from tests.units.fake_appium import AppiumServer

    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    monkeypatch.setattr(subprocess, "run", _fake_run(adb_out=_ADB_OUT, ios_out=_IDEVICE_OUT))
    (tmp_path / "config.yaml").write_text(textwrap.dedent("""
        driver_sources:
          - appium:
              enabled: true
              url: http://appium.test:4723
              capabilities:
                platformName: Android
                appium:options:
                  udid: emulator-5554
                  appPackage: example.android
                  appActivity: .Main
                  systemPort: 8200
        elements_sources:
          - appium_find_element: {enabled: true}
        live_device_profiles:
          ios:
            capabilities:
              appium:options:
                bundleId: example.ios
                udid: stale-ios-id
                existingSessionId: stale-session
    """), encoding="utf-8")
    connected = set()
    if camera_enabled:
        from types import SimpleNamespace
        from optics_framework.engines.elementsources import camera_screenshot

        def open_webcam(*args):
            assert not connected, "the old and replacement sessions opened the same webcam"
            token = object()
            connected.add(token)
            return SimpleNamespace(release=lambda: connected.remove(token))

        monkeypatch.setattr(camera_screenshot, "open_webcam", open_webcam)
        monkeypatch.setattr(camera_screenshot.camera_lens, "uvc_lens", lambda: None)
        config_path = tmp_path / "config.yaml"
        config_path.write_text(config_path.read_text().replace(
            "  - appium_find_element: {enabled: true}",
            "  - appium_find_element: {enabled: true}\n"
            "  - camera_screenshot: {enabled: true, capabilities: {camera_index: 0}}",
        ))

    ctrl = LiveController(str(tmp_path))
    field = Row("1", "Password", "EditText", ("input",), secret=True)
    monkeypatch.setattr(ctrl, "_screen", lambda: Snapshot((field,), "", (field,)))

    def focus_ordinary_field():
        ctrl._session_elements().add_element("ordinary", "old-field")
        ctrl.keyword_map["press_element"] = lambda element: None
        assert ctrl.run_keyword("press_element ${ordinary}").recorded

    def check_recording(masked):
        ctrl.keyword_map["enter_text"] = lambda text: None
        assert ctrl.run_keyword("enter_text sample-value").recorded
        recorded = ctrl.recorded[-1][1]
        if masked:
            assert len(recorded) == 1
            assert "${" in recorded[0]
            assert "sample-value" not in recorded[0]
        else:
            assert recorded == ["sample-value"]

    try:
        ctrl.keyword_map["launch_app"]()
        focus_ordinary_field()
        original = ctrl.session_id
        assert len(connected) == int(camera_enabled)
        if failure:
            if failure == "startup":
                server.answers["new_session"] = WebDriverException("synthetic startup failure")
                error = "synthetic startup failure"
            else:
                ctrl.config.live_device_profiles.clear()
                error = r"Configure live_device_profiles\.ios"
            with pytest.raises(OpticsError, match=error):
                ctrl.switch_device("00008030-001A2D3E1234567A")
            check_recording(masked=False)
            assert ctrl.session_id == original
            assert ctrl.active_target_label == "emulator-5554"
            assert ctrl.keyword_map["get_driver_session_id"]() == "session-1"
            assert list(ctrl.manager.sessions) == [original]
            assert server.commands("quit") == []
            assert len(connected) == int(camera_enabled)
            return

        ctrl.switch_device("00008030-001A2D3E1234567A")
        check_recording(masked=True)
        android, ios, released = server.commands("new_session", "quit")
        assert android[1]["appium:appPackage"] == "example.android"
        assert ios[1]["platformName"].lower() == "ios"
        assert ios[1]["appium:automationName"] == "XCUITest"
        assert ios[1]["appium:udid"] == "00008030-001A2D3E1234567A"
        assert ios[1]["appium:bundleId"] == "example.ios"
        assert set(ios[1]).isdisjoint({"appium:appPackage", "appium:appActivity", "appium:existingSessionId"})
        assert released == ("quit",)
        assert ctrl.keyword_map["get_driver_session_id"]() == "session-2"
        assert not ctrl.supports_adb_hotplug()

        ctrl.switch_device("ABCD1234", "android")
        returned = server.commands("new_session")[-1][1]
        assert returned["appium:udid"] == "ABCD1234"
        assert returned["appium:appPackage"] == "example.android"
        assert "appium:bundleId" not in returned
        assert ctrl.supports_adb_hotplug()
        assert list(ctrl.manager.sessions) == [ctrl.session_id]

        ctrl.switch_device("emulator-5554", "android")
        released, replacement = server.commands("new_session", "quit")[-2:]
        assert released == ("quit",)
        assert replacement[1]["appium:systemPort"] == 8200
        assert replacement[1]["appium:udid"] == "emulator-5554"

        def reject_once(_caps):
            del server.answers["new_session"]
            raise WebDriverException("device disconnected")

        server.answers["new_session"] = reject_once
        previous = ctrl.session_id
        focus_ordinary_field()
        with pytest.raises(OpticsError, match="device disconnected"):
            ctrl.switch_device("ABCD1234", "android")
        assert list(ctrl.manager.sessions) == [previous]
        assert ctrl.active_target_label == "emulator-5554"
        check_recording(masked=True)
        assert server.commands("new_session")[-1][1]["appium:udid"] == "emulator-5554"
        assert ctrl.keyword_map["get_driver_session_id"]()
        assert len(connected) == int(camera_enabled)
    finally:
        ctrl.teardown()
        assert not connected


class _FakeManager:
    def terminate_session(self, _session_id):
        return None


def _teardown_shell(artifacts_dir: str) -> LiveController:
    """A LiveController shell wired just enough to exercise teardown()."""
    ctrl = LiveController.__new__(LiveController)
    ctrl._artifacts_dir = artifacts_dir
    ctrl.session_id = "sid"
    ctrl.manager = _FakeManager()
    ctrl._live_log_handler = None  # makes _teardown_live_logging a no-op
    return ctrl


class TestArtifactsPersistence:
    def test_teardown_removes_empty_dir(self):
        d = tempfile.mkdtemp(prefix="optics_live_shots_")
        _teardown_shell(d).teardown()
        # An empty session dir is cleaned up so it doesn't litter.
        assert not os.path.isdir(d)
