"""Set Network on Appium: Android's Wi-Fi, mobile data and airplane mode, put back as they were when the session ends."""
import pytest
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.shop.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "com.shop.app"}
LINUX = {"platformName": "Linux", "appium:automationName": "Xa11y", "appium:app": "mousepad"}
CONNECTIVITY = ("mobile: getConnectivity", "mobile: setConnectivity")
CONNECTED = {"wifi": True, "data": True, "airplaneMode": False}
OFFLINE = {"wifi": False, "data": False}
PHONE_A = {"deviceUDID": "emulator-5554"}


def android(monkeypatch, before=CONNECTED, set_connectivity=None, device=PHONE_A, capabilities=ANDROID):
    """An Appium session on a phone whose Wi-Fi, mobile data and airplane mode start as ``before``; the session
    reports the phone as ``device`` does."""
    answers = {"mobile: getConnectivity": lambda _: dict(before)}
    if set_connectivity is not None:
        answers["mobile: setConnectivity"] = set_connectivity
    server = AppiumServer(answers, device=device)
    return started_driver(monkeypatch, server, capabilities), server


def sent(server):
    return [entry[1] for entry in server.commands("mobile: setConnectivity")]


@pytest.mark.parametrize(("before", "online"), [
    (CONNECTED, {"airplaneMode": False, "wifi": True, "data": True}),
    ({"wifi": True, "data": False, "airplaneMode": False}, {"airplaneMode": False, "wifi": True, "data": False}),
    ({"wifi": False, "data": False, "airplaneMode": True}, {"airplaneMode": False, "wifi": True, "data": True}),
], ids=["wifi and data", "wifi only", "airplane mode"])
def test_a_phone_goes_offline_and_online_and_ends_the_session_as_it_started(monkeypatch, before, online):
    driver, server = android(monkeypatch, before)

    driver.set_network("offline")
    driver.set_network("online")
    driver.set_network("offline")
    driver.terminate()

    assert sent(server) == [OFFLINE, online, OFFLINE, before]
    assert len(server.commands("mobile: getConnectivity")) == 1
    assert server.log.index(("mobile: setConnectivity", before)) < server.log.index(("quit",))


def test_a_session_that_never_changed_the_network_leaves_it_alone(monkeypatch):
    driver, server = android(monkeypatch)

    driver.terminate()

    assert server.commands(*CONNECTIVITY) == []


def test_a_restore_the_device_refuses_still_ends_the_session(monkeypatch):
    calls = []

    def set_connectivity(wanted):
        calls.append(wanted)
        if len(calls) > 1:
            raise WebDriverException("svc wifi enable failed")

    driver, server = android(monkeypatch, set_connectivity=set_connectivity)
    driver.set_network("offline")

    driver.terminate()

    assert server.commands("quit") == [("quit",)]
    assert driver.driver is None


def test_a_change_the_device_refuses_fails_the_step_with_e0401(monkeypatch):
    driver, server = android(monkeypatch, set_connectivity=WebDriverException("io.appium.settings is not installed"))

    with pytest.raises(OpticsError) as caught:
        driver.set_network("offline")

    assert caught.value.code == Code.E0401
    assert "io.appium.settings is not installed" in str(caught.value)
    driver.terminate()
    assert sent(server) == [OFFLINE]


@pytest.mark.parametrize(("capabilities", "supported"), [(ANDROID, True), (IOS, False), (LINUX, False)],
                         ids=["android", "ios", "desktop"])
def test_only_android_offers_set_network(monkeypatch, capabilities, supported):
    driver = started_driver(monkeypatch, AppiumServer(), capabilities)

    assert driver.supports("set_network") is supported


@pytest.mark.parametrize("capabilities", [IOS, LINUX], ids=["ios", "desktop"])
def test_ios_and_desktop_refuse_set_network_with_e0105_and_send_nothing(monkeypatch, capabilities):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, capabilities)

    with pytest.raises(OpticsError) as caught:
        driver.set_network("offline")

    assert caught.value.code == Code.E0105
    assert server.commands(*CONNECTIVITY) == []


@pytest.mark.parametrize("replacement_starts", [True, False], ids=["replacement starts", "replacement fails"])
def test_a_new_session_puts_the_network_back_before_the_old_one_quits(monkeypatch, replacement_starts):
    driver, server = android(monkeypatch)
    driver.set_network("offline")

    if replacement_starts:
        driver.start_session()
    else:
        server.answers["new_session"] = WebDriverException("could not start a new session")
        with pytest.raises(OpticsError):
            driver.start_session()

    assert sent(server) == [OFFLINE, CONNECTED]
    assert server.log.index(("mobile: setConnectivity", CONNECTED)) < server.log.index(("quit",))
    if replacement_starts:
        driver.set_network("offline")
        assert len(server.commands("mobile: getConnectivity")) == 2


def test_a_session_that_died_offline_leaves_the_restore_to_the_next_one(monkeypatch):
    driver, server = android(monkeypatch)
    driver.set_network("offline")
    server.answers["mobile: setConnectivity"] = InvalidSessionIdException("session-1 is gone")

    driver.start_session()
    del server.answers["mobile: setConnectivity"]
    driver.terminate()

    assert sent(server) == [OFFLINE, CONNECTED, CONNECTED]
    assert server.log[-2:] == [("mobile: setConnectivity", CONNECTED), ("quit",)]


def test_a_session_that_reports_no_phone_restores_only_the_network_it_saved(monkeypatch):
    wifi_only = {"wifi": True, "data": False, "airplaneMode": False}
    driver, server = android(monkeypatch, device={})
    driver.set_network("offline")
    server.answers["mobile: setConnectivity"] = InvalidSessionIdException("session-1 is gone")

    driver.start_session()
    del server.answers["mobile: setConnectivity"]
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED]

    server.answers["mobile: getConnectivity"] = lambda _: dict(wifi_only)
    driver.start_session()
    driver.set_network("offline")
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED, OFFLINE, wifi_only]


@pytest.mark.parametrize("configured", ["appium:udid", "deviceUDID"])
def test_an_attached_session_never_gets_the_network_of_the_phone_its_configured_udid_names(monkeypatch, configured):
    driver, server = android(monkeypatch, capabilities={**ANDROID, configured: PHONE_A["deviceUDID"]})
    driver.set_network("offline")
    server.answers["mobile: setConnectivity"] = InvalidSessionIdException("session-1 is gone")
    server.answers["getSession"] = {"value": {"capabilities": {"platformName": "Android"}}}

    driver.attach_to_session("session-on-phone-b")
    del server.answers["mobile: setConnectivity"]
    driver.terminate()

    assert sent(server) == [OFFLINE, CONNECTED]
    assert server.log[-1] == ("quit",)


def test_a_phone_left_offline_gets_its_own_network_back_and_never_another_phones(monkeypatch):
    phone_a, phone_b = {"deviceUDID": "emulator-5554"}, {"deviceUDID": "emulator-5556"}
    wifi_only = {"wifi": True, "data": False, "airplaneMode": False}
    driver, server = android(monkeypatch)
    server.device = phone_a
    driver.start_session()
    driver.set_network("offline")
    server.answers["mobile: setConnectivity"] = InvalidSessionIdException("session-2 is gone")

    server.device = phone_b
    driver.start_session()
    del server.answers["mobile: setConnectivity"]
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED]

    server.answers["mobile: getConnectivity"] = lambda _: dict(wifi_only)
    driver.start_session()
    driver.set_network("offline")
    driver.terminate()
    server.device = phone_a
    driver.start_session()
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED, OFFLINE, wifi_only, CONNECTED]


def test_a_saved_network_never_crosses_to_another_appium_server(monkeypatch):
    driver, server = android(monkeypatch)
    driver.set_network("offline")
    server.answers["mobile: setConnectivity"] = InvalidSessionIdException("session-1 is gone")
    server.answers["getSession"] = {"value": {"capabilities": {"platformName": "Android", **PHONE_A}}}

    driver.attach_to_session("session-on-other-server", executor_url="http://other.appium.test:4723")
    del server.answers["mobile: setConnectivity"]
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED]

    driver.start_session()
    driver.terminate()
    assert sent(server) == [OFFLINE, CONNECTED, CONNECTED]
