import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import InvalidSessionIdException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.appium import Appium
from tests.units.fake_appium import AppiumServer, appium_driver, started_driver
from tests.units.fakes import Phone, PhoneDriver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}


def test_a_detached_session_keeps_running_on_the_driver_that_reattaches(monkeypatch):
    server = AppiumServer()
    first = started_driver(monkeypatch, server, ANDROID)

    handover = first.get_reattach_params()
    first.detach()
    second = appium_driver(monkeypatch, server, ANDROID)

    assert second.reattach(handover) == "session-1"
    second.press_keycode("4")
    assert (server.sessions, server.commands("quit")) == (1, [])
    assert server.commands("press_keycode") == [("press_keycode", 4)]
    assert "appium.test" not in str(handover)


@pytest.mark.parametrize(("answers", "handover", "code"), [
    ({"get_window_size": InvalidSessionIdException("A session is either terminated or not started")},
     {"reattach_handle": "session-1"}, Code.E0102),
    # a server that cannot be reached may still hold the session, so the handoff can be tried again
    ({"get_window_size": MaxRetryError(None, "http://appium.test/session/session-1/window/rect", NewConnectionError(None, "refused"))},
     {"reattach_handle": "session-1"}, Code.E0101),
    ({}, {}, Code.E0104),
    ({}, {"reattach_handle": ""}, Code.E0104),
], ids=["the server dropped the session", "the server cannot be reached", "no handle", "an empty handle"])
def test_a_reattach_that_cannot_find_the_session_fails_and_starts_none(monkeypatch, answers, handover, code):
    server = AppiumServer(answers)
    driver = appium_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as err:
        driver.reattach(handover)

    assert err.value.code == code
    assert (server.sessions, driver.get_session_id()) == (0, None)


def test_a_remote_caller_reattaches_only_where_its_session_could_start(monkeypatch):
    monkeypatch.delenv("OPTICS_DRIVER_ALLOWED_HOSTS", raising=False)
    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    driver = Appium({"url": "http://169.254.169.254:4723", "capabilities": ANDROID},
                    event_sdk=EventSDK(ConfigHandler(Config(remote_caller=True))))

    with pytest.raises(OpticsError) as started:
        driver.start_session()
    with pytest.raises(OpticsError) as reattached:
        driver.reattach({"reattach_handle": "session-1"})

    assert (started.value.code, reattached.value.code) == (Code.E0501, Code.E0501)
    assert (server.log, driver.get_session_id()) == ([], None)


@pytest.mark.parametrize("remote", [False, True], ids=["a local caller", "a remote caller"])
def test_only_a_local_caller_reads_the_servers_reply_to_a_failed_reattach(monkeypatch, remote):
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    server = AppiumServer({"get_window_size": InvalidSessionIdException("no session-1 for tenant 7")})
    driver = appium_driver(monkeypatch, server, ANDROID, remote_caller=remote)

    with pytest.raises(OpticsError) as err:
        driver.reattach({"reattach_handle": "session-1"})

    assert err.value.code == Code.E0102
    assert ("tenant 7" in str(err.value.to_payload())) is not remote


def test_a_driver_holding_another_session_refuses_to_reattach_and_keeps_it(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as err:
        driver.reattach({"reattach_handle": "session-9"})

    assert err.value.code == Code.E0102
    assert (driver.get_session_id(), server.commands("quit")) == ("session-1", [])
    assert driver.reattach({"reattach_handle": "session-1"}) == "session-1"


def test_a_held_session_the_server_has_dropped_is_not_taken_back(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, ANDROID)
    server.answers["get_window_size"] = InvalidSessionIdException("A session is either terminated or not started")

    with pytest.raises(OpticsError) as err:
        driver.reattach({"reattach_handle": "session-1"})

    assert (err.value.code, driver.get_session_id()) == (Code.E0102, None)


def test_a_driver_with_no_session_has_nothing_to_hand_over(monkeypatch):
    driver = appium_driver(monkeypatch, AppiumServer(), ANDROID)
    with pytest.raises(OpticsError) as err:
        driver.get_reattach_params()
    assert err.value.code == Code.E0101


class _EndingPhoneDriver(PhoneDriver):
    def terminate(self):
        self.phone.gone = True


def test_a_driver_that_does_not_opt_in_ends_its_session_on_detach_and_cannot_be_moved(monkeypatch):
    phone = Phone([])
    driver = _EndingPhoneDriver(phone)

    driver.detach()

    assert phone.gone is True
    assert (driver.supports_session_migration, driver.supports("reattach")) == (False, False)
    assert appium_driver(monkeypatch, AppiumServer(), ANDROID).supports("reattach") is True
    for handover in (driver.get_reattach_params, lambda: driver.reattach({"reattach_handle": "x"})):
        with pytest.raises(OpticsError) as err:
            handover()
        assert err.value.code == Code.E0105
