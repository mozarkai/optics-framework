"""Launch App keeps a session the server still holds, starts a new one when the server has dropped it, and opens the app or deep link it names."""
import pytest
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.common.error import OpticsError
from tests.units.fake_appium import AppiumServer, appium_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}


def launched(monkeypatch, probe):
    server = AppiumServer({"get_window_size": probe})
    driver = appium_driver(monkeypatch, server, ANDROID)
    driver.start_session()
    return driver.launch_app(), server


def test_a_session_that_cannot_answer_the_probe_is_kept(monkeypatch):
    session, server = launched(monkeypatch, WebDriverException("unknown command: window rect"))
    assert (session, server.sessions) == ("session-1", 1)
    assert server.commands("activate_app") == [("activate_app", "in.app")]


def test_a_session_the_server_dropped_is_started_again(monkeypatch):
    session, server = launched(monkeypatch, InvalidSessionIdException("A session is either terminated or not started"))
    assert (session, server.sessions) == ("session-2", 2)


def test_with_no_session_launch_starts_one_without_a_probe(monkeypatch):
    server = AppiumServer()
    assert appium_driver(monkeypatch, server, ANDROID).launch_app() == "session-1"
    assert server.commands("get_window_size") == []


@pytest.mark.parametrize(("target", "sent"), [
    pytest.param("in.other", [("activate_app", "in.other")], id="an app id"),
    pytest.param("myapp://orders/7", [("mobile: deepLink", {"url": "myapp://orders/7"})], id="a deep link"),
])
def test_launch_app_on_a_live_session_opens_what_it_names(monkeypatch, target, sent):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, ANDROID)
    driver.start_session()
    driver.launch_app(target)
    assert server.commands("activate_app", "mobile: deepLink") == sent


@pytest.mark.parametrize("dropped", [False, True])
def test_handoff_attaches_without_launching_or_quitting(monkeypatch, dropped):
    server = AppiumServer()
    source = appium_driver(monkeypatch, server, ANDROID)
    driver_id = source.launch_app()
    source.launch_app("in.other")
    source.detach()
    destination = appium_driver(monkeypatch, server, ANDROID)
    if dropped:
        server.answers["get_window_size"] = InvalidSessionIdException("The session ended")
        with pytest.raises(OpticsError, match="Failed to attach"):
            destination.attach_existing_session(driver_id)
        assert destination.get_driver_session_id() is None
    else:
        destination.attach_existing_session(driver_id)
        assert destination.get_driver_session_id() == driver_id
    assert (server.sessions, server.front) == (1, "in.other")
    assert server.commands("quit") == []


def test_handoff_keeps_the_source_when_the_probe_is_unsupported(monkeypatch):
    server = AppiumServer({"get_window_size": WebDriverException("unknown command: window rect")})
    source = appium_driver(monkeypatch, server, ANDROID)
    driver_id = source.launch_app()
    with pytest.raises(OpticsError, match="Cannot verify this session for handoff"):
        source.detach()
    assert source.get_driver_session_id() == driver_id
    assert server.commands("close_connection", "quit") == []
