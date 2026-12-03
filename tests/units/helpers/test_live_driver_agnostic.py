import os
import subprocess
import tempfile
import textwrap

import pytest

from optics_framework.helper import live as live_mod
from optics_framework.helper.live import LiveController
from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.session_manager import SessionManager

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
