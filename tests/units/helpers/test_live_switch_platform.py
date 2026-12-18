"""Tests for cross-platform capability reconfiguration in ``LiveController.switch_device``."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from optics_framework.common.config_handler import Config, ConfigHandler, DependencyConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData, TemplateData
from optics_framework.engines.drivers.appium_platforms import supported_platforms
from optics_framework.helper import live_tui
from optics_framework.helper.live import LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _make_controller(tmp_path, start_caps, devices, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "driver_sources": [
                    {"appium": {"enabled": True, "url": "http://localhost:4723", "capabilities": dict(start_caps)}}
                ]
            }
        ),
        encoding="utf-8",
    )

    ctrl = LiveController.__new__(LiveController)
    ctrl.device = None
    ctrl.driver_type = "appium"
    ctrl.session_id = "sess-1"
    ctrl.config = Config(
        driver_sources=[{"appium": DependencyConfig(enabled=True, capabilities=dict(start_caps))}]
    )
    caps = ctrl.config.driver_sources[0]["appium"].capabilities
    ctrl.active_target_label = caps.get("udid")
    ctrl.templates = TemplateData()
    session = SimpleNamespace(
        driver=None,
        elements=ElementData(),
        modules=None,
        apis=None,
        config=ctrl.config,
        config_handler=ConfigHandler(ctrl.config),
        group=SimpleNamespace(elements=ElementData(), devices={}),
    )
    ctrl.session = session
    ctrl.manager = MagicMock()
    ctrl.manager.create_session.return_value = "sess-2"
    ctrl.manager.get_session.return_value = session

    monkeypatch.setattr(ctrl, "list_devices", lambda: list(devices))
    monkeypatch.setattr(ctrl, "_enabled_driver_caps", lambda: caps)
    return ctrl, config_path


@pytest.mark.parametrize(
    ("start_caps", "devices", "target_udid", "expected_caps", "absent_keys"),
    [
        pytest.param(
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appPackage": "com.example.app",
                "udid": "emulator-5554",
                "deviceName": "emulator-5554",
            },
            [("emulator-5554", "android"), ("00008110-001", "ios")],
            "00008110-001",
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "bundleId": "com.example.app",
                "udid": "00008110-001",
                "deviceName": "00008110-001",
            },
            ("appPackage", "appium:bundleId"),
            id="android-to-ios",
        ),
        pytest.param(
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "bundleId": "com.example.app",
                "udid": "00008110-001",
                "deviceName": "00008110-001",
            },
            [("emulator-5554", "android"), ("00008110-001", "ios")],
            "emulator-5554",
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appPackage": "com.example.app",
                "udid": "emulator-5554",
                "deviceName": "emulator-5554",
            },
            ("bundleId", "appium:appPackage"),
            id="ios-to-android",
        ),
        pytest.param(
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appium:appPackage": "com.example.app",
                "udid": "emulator-5554",
                "deviceName": "emulator-5554",
            },
            [("00008110-001", "ios")],
            "00008110-001",
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "appium:bundleId": "com.example.app",
                "udid": "00008110-001",
                "deviceName": "00008110-001",
            },
            ("appium:appPackage", "bundleId"),
            id="android-to-ios-prefixed-app-id",
        ),
        pytest.param(
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "appium:bundleId": "com.example.app",
                "udid": "00008110-001",
                "deviceName": "00008110-001",
            },
            [("emulator-5554", "android")],
            "emulator-5554",
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appium:appPackage": "com.example.app",
                "udid": "emulator-5554",
                "deviceName": "emulator-5554",
            },
            ("appium:bundleId", "appPackage"),
            id="ios-to-android-prefixed-app-id",
        ),
        pytest.param(
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appPackage": "com.example.app",
                "udid": "emulator-5554",
                "deviceName": "emulator-5554",
            },
            [("emulator-5554", "android"), ("emulator-5556", "android")],
            "emulator-5556",
            {
                "platformName": "Android",
                "automationName": "UiAutomator2",
                "appPackage": "com.example.app",
                "udid": "emulator-5556",
                "deviceName": "emulator-5556",
            },
            (),
            id="same-platform-android",
        ),
        pytest.param(
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "bundleId": "com.example.app",
                "udid": "00008110-001",
                "deviceName": "00008110-001",
            },
            [("00008110-001", "ios"), ("00008110-002", "ios")],
            "00008110-002",
            {
                "platformName": "iOS",
                "automationName": "XCUITest",
                "bundleId": "com.example.app",
                "udid": "00008110-002",
                "deviceName": "00008110-002",
            },
            (),
            id="same-platform-ios",
        ),
    ],
)
def test_switch_device_reconfigures_platform_caps(
    tmp_path, monkeypatch, start_caps, devices, target_udid, expected_caps, absent_keys
):
    ctrl, config_path = _make_controller(tmp_path, start_caps, devices, monkeypatch)
    before_disk = config_path.read_text(encoding="utf-8")

    ctrl.switch_device(target_udid)

    ctrl.manager.terminate_session.assert_called_once_with("sess-1")
    ctrl.manager.create_session.assert_called_once()
    created_config = ctrl.manager.create_session.call_args.args[0]
    rebuilt_caps = created_config.driver_sources[0]["appium"].capabilities
    assert rebuilt_caps == expected_caps
    for key in absent_keys:
        assert key not in rebuilt_caps
    assert ctrl.active_target_label == target_udid
    assert config_path.read_text(encoding="utf-8") == before_disk


def test_switch_device_unknown_device_keeps_caps_and_warns_once(tmp_path, monkeypatch, internal_log):
    start_caps = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "appPackage": "com.example.app",
        "udid": "emulator-5554",
        "deviceName": "emulator-5554",
    }
    ctrl, _ = _make_controller(tmp_path, start_caps, [("emulator-5554", "android")], monkeypatch)

    ctrl.switch_device("unlisted-99")

    ctrl.manager.create_session.assert_called_once()
    rebuilt_caps = ctrl.manager.create_session.call_args.args[0].driver_sources[0]["appium"].capabilities
    assert rebuilt_caps == {**start_caps, "udid": "unlisted-99", "deviceName": "unlisted-99"}
    assert ctrl.active_target_label == "unlisted-99"
    warnings = [msg for level, msg in internal_log if level == "WARNING"]
    assert len(warnings) == 1
    assert "unlisted-99" in warnings[0]


def test_switch_device_unsupported_platform_refuses_with_e0501_and_surfaces_in_tui(tmp_path, monkeypatch):
    start_caps = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "appPackage": "com.example.app",
        "udid": "emulator-5554",
        "deviceName": "emulator-5554",
    }
    ctrl, _ = _make_controller(tmp_path, start_caps, [("bb-01", "blackberry")], monkeypatch)

    with pytest.raises(OpticsError) as exc:
        ctrl.switch_device("bb-01")
    assert exc.value.code == Code.E0501
    assert supported_platforms() in exc.value.message
    ctrl.manager.terminate_session.assert_not_called()
    ctrl.manager.create_session.assert_not_called()
    assert ctrl.config.driver_sources[0]["appium"].capabilities == start_caps

    async def _run_tui_switch():
        tui = live_tui.LiveTUI(ctrl)
        tasks = []
        app = SimpleNamespace(
            create_background_task=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
            invalidate=lambda: None,
        )
        monkeypatch.setattr(live_tui, "get_app", lambda: app)
        tui.input_buffer.text = "/device bb-01"
        tui._on_enter()
        await asyncio.wait_for(tasks[0], 5)
        return "\n".join(entry.message or entry.raw for entry in tui.entries)

    output = asyncio.run(_run_tui_switch())
    assert "Device switch failed:" in output
    assert supported_platforms() in output


def test_switch_device_keeps_an_identifier_the_project_sets_for_the_target_platform(tmp_path, monkeypatch):
    start_caps = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "appPackage": "com.example.android",
        "bundleId": "com.example.ios",
        "udid": "emulator-5554",
        "deviceName": "emulator-5554",
    }
    ctrl, _ = _make_controller(
        tmp_path, start_caps, [("emulator-5554", "android"), ("00008110-001", "ios")], monkeypatch
    )

    ctrl.switch_device("00008110-001")

    rebuilt = ctrl.manager.create_session.call_args.args[0].driver_sources[0]["appium"].capabilities
    assert rebuilt["bundleId"] == "com.example.ios"
    assert rebuilt["appPackage"] == "com.example.android"
    assert rebuilt["platformName"] == "iOS"


def test_switch_device_migrates_an_app_id_that_sits_in_grouped_appium_options(tmp_path, monkeypatch):
    start_caps = {
        "platformName": "Android",
        "appium:options": {"appPackage": "com.example.android", "automationName": "UiAutomator2"},
        "udid": "emulator-5554",
        "deviceName": "emulator-5554",
    }
    ctrl, _ = _make_controller(tmp_path, start_caps, [("00008110-001", "ios")], monkeypatch)

    ctrl.switch_device("00008110-001")

    rebuilt = ctrl.manager.create_session.call_args.args[0].driver_sources[0]["appium"].capabilities
    assert rebuilt["platformName"] == "iOS"
    assert rebuilt["automationName"] == "XCUITest"
    assert rebuilt.get("appium:bundleId") == "com.example.android"
    assert "appium:options" not in rebuilt


def test_switch_device_refreshes_the_hotplug_monitor_to_the_new_platform(tmp_path, monkeypatch):
    start_caps = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "appPackage": "com.example.android",
        "udid": "emulator-5554",
        "deviceName": "emulator-5554",
    }
    ctrl, _ = _make_controller(
        tmp_path, start_caps, [("emulator-5554", "android"), ("00008110-001", "ios")], monkeypatch
    )
    app = SimpleNamespace(create_background_task=lambda coro: coro.close(), invalidate=lambda: None)
    monkeypatch.setattr(live_tui, "get_app", lambda: app)
    tui = live_tui.LiveTUI(ctrl)

    tui._start_device_monitor()
    assert tui._device_monitor_running is True

    ctrl.switch_device("00008110-001")
    tui._refresh_device_monitor()
    assert tui._device_monitor_running is False

    auto_switched = []
    monkeypatch.setattr(tui, "_switch_device", lambda serial, **kwargs: auto_switched.append(serial))
    tui._auto_init_device("emulator-5556", app)
    assert auto_switched == []

    ctrl.switch_device("emulator-5554")
    tui._refresh_device_monitor()
    assert tui._device_monitor_running is True
