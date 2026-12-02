import pytest
from selenium.common.exceptions import InvalidSessionIdException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.appium import Appium
from tests.units.fake_appium import AppiumServer, appium_driver


ANDROID_CAPS = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "in.app",
    "appium:udid": "emulator-5554",
}


def test_appium_declares_session_migration_support():
    assert Appium.supports_session_migration is True


def test_get_reattach_params_live_and_unstarted(monkeypatch):
    server = AppiumServer(device={"deviceUDID": "live-udid-1"})
    driver = appium_driver(monkeypatch, server, ANDROID_CAPS)

    unstarted = driver.get_reattach_params()
    assert unstarted["endpoint"] == "http://appium.test:4723"
    assert unstarted["device_id"] == "emulator-5554"
    assert unstarted["reattach_handle"] is None
    assert unstarted["capabilities"]["appium:appPackage"] == "in.app"

    sid = driver.start_session()
    live = driver.get_reattach_params()
    assert live["endpoint"] == "http://appium.test:4723"
    assert live["device_id"] == "live-udid-1"
    assert live["reattach_handle"] == sid
    assert live["capabilities"]["deviceUDID"] == "live-udid-1"
    assert live["capabilities"]["appium:appPackage"] == "in.app"


def test_get_reattach_params_falls_back_to_device_name_or_none(monkeypatch):
    server = AppiumServer()
    named_driver = appium_driver(
        monkeypatch,
        server,
        {"platformName": "Android", "appium:deviceName": "Pixel_8"},
    )
    assert named_driver.get_reattach_params()["device_id"] == "Pixel_8"

    bare_driver = appium_driver(monkeypatch, server, {"platformName": "Android"})
    assert bare_driver.get_reattach_params()["device_id"] is None


def test_detach_drops_local_state_without_quitting_remote_session(monkeypatch):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, ANDROID_CAPS)
    driver.start_session()
    driver._known_web_contexts[("session-1", "in.app")] = ("WEBVIEW_in.app", 1)
    driver._frozen_web_contexts.add(("WEBVIEW_1", "https://example.test", "Example"))
    driver._tv = ("session-1", object())  # type: ignore[assignment]
    driver._ios_web_context = "WEBVIEW_1"
    driver._attached_tabs.append("tab-1")

    driver.detach()

    assert driver.driver is None
    assert driver.ui_helper is None
    assert driver.get_driver_session_id() is None
    assert driver._known_web_contexts == {}
    assert driver._frozen_web_contexts == set()
    assert driver._tv is None
    assert driver._ios_web_context is None
    assert driver._attached_tabs == []
    assert server.commands("quit") == []


def test_detach_and_strict_reattach_rebinds_without_creating_new_session(monkeypatch):
    server = AppiumServer(
        answers={
            "getSession": {
                "value": {
                    "capabilities": {
                        "platformName": "Android",
                        "deviceUDID": "emulator-5554",
                    }
                }
            }
        }
    )
    driver_a = appium_driver(monkeypatch, server, ANDROID_CAPS)
    sid = driver_a.start_session()
    assert server.sessions == 1
    params = driver_a.get_reattach_params()
    driver_a.detach()

    from appium import webdriver as appium_webdriver

    driver_b = appium_driver(
        monkeypatch,
        server,
        {"platformName": "Android", "appium:appPackage": "in.app"},
    )
    seen_executors: list[str] = []
    base_remote = server.remote

    class _RecordingRemote(base_remote):
        def __init__(self, command_executor=None, *args, **kwargs):
            seen_executors.append(command_executor)
            super().__init__(command_executor=command_executor, *args, **kwargs)

    monkeypatch.setattr(appium_webdriver, "Remote", _RecordingRemote)
    reattached_endpoint = "http://remote-appium.test:4725"
    params["endpoint"] = reattached_endpoint
    driver_b.reattach(params, strict=True)

    assert seen_executors == [reattached_endpoint]
    assert server.sessions == 1
    assert driver_b.get_driver_session_id() == sid
    assert driver_b.ui_helper is not None
    assert driver_b.appium_server_url == reattached_endpoint
    assert driver_b.get_reattach_params()["device_id"] == "emulator-5554"

    driver_b.press_keycode("3")
    assert server.commands("press_keycode") == [("press_keycode", 3)]


@pytest.mark.parametrize("bad_params", [{}, {"reattach_handle": None}, {"reattach_handle": "   "}])
def test_reattach_missing_handle_strict_vs_non_strict(monkeypatch, bad_params):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, ANDROID_CAPS)

    with pytest.raises(OpticsError) as exc_info:
        driver.reattach(bad_params, strict=True)
    assert exc_info.value.code == Code.E0105
    assert driver.driver is None
    assert server.sessions == 0

    driver.reattach(bad_params, strict=False)
    assert driver.driver is None
    assert server.sessions == 0


@pytest.mark.parametrize(
    "answers",
    [
        {"get_window_size": InvalidSessionIdException("session terminated")},
        {"getSession": InvalidSessionIdException("session terminated")},
        {
            "get_window_size": MaxRetryError(
                pool=None,  # type: ignore[arg-type]
                url="http://appium.test:4723/session/session-1/window/rect",
                reason=NewConnectionError(None, "connection refused"),  # type: ignore[arg-type]
            )
        },
    ],
)
def test_reattach_dead_or_unreachable_session_fails_closed(monkeypatch, answers):
    server = AppiumServer(answers=answers)
    driver = appium_driver(monkeypatch, server, ANDROID_CAPS)
    params = {
        "endpoint": "http://other-host:4723",
        "reattach_handle": "stale-session-99",
        "capabilities": {"platformName": "Android", "appium:udid": "other-udid"},
    }

    with pytest.raises(OpticsError) as exc_info:
        driver.reattach(params, strict=True)
    assert exc_info.value.code == Code.E0105
    assert driver.driver is None
    assert driver.ui_helper is None
    assert driver.appium_server_url == "http://appium.test:4723"
    assert driver.capabilities["appium:udid"] == "emulator-5554"
    assert server.sessions == 0

    driver.reattach(params, strict=False)
    assert driver.driver is None
    assert server.sessions == 0


def test_reattach_unrecognized_probe_failures_fail_closed_unless_get_session_confirms_alive(monkeypatch):
    from selenium.common.exceptions import WebDriverException

    unverified_server = AppiumServer(
        answers={
            "getSession": RuntimeError("unsupported"),
            "get_window_size": WebDriverException("unknown command: window rect"),
        }
    )
    drv_fail = appium_driver(monkeypatch, unverified_server, ANDROID_CAPS)
    with pytest.raises(OpticsError) as exc_info:
        drv_fail.reattach({"reattach_handle": "sess-1", "endpoint": "http://appium.test:4723"}, strict=True)
    assert exc_info.value.code == Code.E0105
    assert drv_fail.driver is None

    verified_server = AppiumServer(
        answers={
            "getSession": {"value": {"capabilities": {"platformName": "Android"}}},
            "get_window_size": WebDriverException("unknown command: window rect"),
        }
    )
    drv_ok = appium_driver(monkeypatch, verified_server, ANDROID_CAPS)
    drv_ok.reattach({"reattach_handle": "sess-1", "endpoint": "http://appium.test:4723"}, strict=True)
    assert drv_ok.get_driver_session_id() == "sess-1"

    null_value_server = AppiumServer(
        answers={
            "getSession": {"value": None},
            "get_window_size": WebDriverException("unknown command: window rect"),
        }
    )
    drv_null = appium_driver(monkeypatch, null_value_server, ANDROID_CAPS)
    with pytest.raises(OpticsError) as exc_null:
        drv_null.reattach({"reattach_handle": "sess-1", "endpoint": "http://appium.test:4723"}, strict=True)
    assert exc_null.value.code == Code.E0105

    from optics_framework.engines.drivers import appium as appium_mod

    class _ReadOnlyCapsRemote(type(drv_ok.driver)):
        @property
        def capabilities(self):
            return self.caps

    monkeypatch.setattr(appium_mod.webdriver, "Remote", _ReadOnlyCapsRemote)
    drv_readonly = appium_driver(monkeypatch, verified_server, ANDROID_CAPS)
    drv_readonly.reattach({"reattach_handle": "sess-1", "endpoint": "http://appium.test:4723"}, strict=True)
    assert drv_readonly.get_driver_session_id() == "sess-1"
