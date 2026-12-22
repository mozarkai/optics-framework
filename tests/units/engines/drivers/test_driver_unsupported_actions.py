"""Unsupported actions on drivers are excluded from MCP keyword discovery."""
from unittest.mock import MagicMock

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.agent_core import runs_on
from optics_framework.engines.drivers.chrome import Chrome
from optics_framework.engines.drivers.selenium import SeleniumDriver
from optics_framework.engines.drivers.tn3270 import Tn3270
from tests.units.fake_appium import AppiumServer, started_driver
from tests.units.fakes import Node, Phone, phone_keywords

_SELENIUM_CONFIG = {
    "url": "http://localhost:4444/wd/hub",
    "capabilities": {"browserName": "chrome"},
}


def _make_selenium_driver() -> SeleniumDriver:
    return SeleniumDriver(config=_SELENIUM_CONFIG, event_sdk=MagicMock())


class TestSeleniumUnsupportedCapabilities:
    def test_mcp_filtering_excludes_unsupported_selenium_keywords(self, tmp_path):
        driver = _make_selenium_driver()
        built = phone_keywords(Phone((Node("Card", (60, 80)),)), tmp_path)
        excluded = (
            built.action_keyword.press_keycode,
            built.action_keyword.swipe,
            built.action_keyword.swipe_by_percentage,
            built.action_keyword.swipe_from_element,
            built.app_management.get_app_version,
            built.app_management.get_driver_session_id,
        )
        assert all(not runs_on(keyword, driver.supports) for keyword in excluded)


def _selenium(browser, **capabilities):
    return lambda monkeypatch: SeleniumDriver(
        {"capabilities": {"browserName": browser, **capabilities}}, event_sdk=MagicMock()
    )


def _playwright(browser):
    def build(monkeypatch):
        playwright = pytest.importorskip("optics_framework.engines.drivers.playwright")
        return playwright.Playwright({"capabilities": {"browser": browser}}, event_sdk=MagicMock())
    return build


def _appium(platform, **capabilities):
    return lambda monkeypatch: started_driver(monkeypatch, AppiumServer(), {"platformName": platform, **capabilities})


def _chrome():
    return lambda monkeypatch: Chrome({"capabilities": {"auto_setup": False, "auto_launch": False}}, event_sdk=MagicMock())


def _tn3270():
    return lambda monkeypatch: Tn3270({"capabilities": {"host": "127.0.0.1"}}, event_sdk=MagicMock())


@pytest.mark.parametrize(("build", "offered"), [
    (_selenium("chrome"), True), (_selenium("firefox"), False),
    (_playwright("chromium"), True), (_playwright("firefox"), True), (_playwright("webkit"), True),
    (_appium("Android"), True), (_appium("iOS"), False), (_appium("Mac", **{"appium:app": "com.apple.TextEdit"}), False),
    (_chrome(), True), (_tn3270(), False),
], ids=["selenium chrome", "selenium firefox", "playwright chromium", "playwright firefox", "playwright webkit",
        "appium android", "appium ios", "appium mac", "chrome bridge", "tn3270"])
def test_mcp_offers_set_network_only_where_the_driver_can_cut_the_network(monkeypatch, build, offered):
    assert runs_on(ActionKeyword.set_network, build(monkeypatch).supports) is offered


@pytest.mark.parametrize(("build", "mocking", "passkey"), [
    (_selenium("chrome"), False, True),
    (_selenium("chrome", capture_responses=True), True, True),
    (_selenium("microsoftedge", capture_responses=True), True, True),
    (_selenium("firefox", capture_responses=True), True, True),
    (_selenium("safari", capture_responses=True), True, False),
    (_playwright("chromium"), True, True),
    (_playwright("firefox"), True, False),
    (_playwright("webkit"), True, False),
    (_appium("Android"), False, False),
    (_chrome(), True, True),
    (_tn3270(), False, False),
], ids=[
    "selenium chrome",
    "selenium chrome capture",
    "selenium edge capture",
    "selenium firefox capture",
    "selenium safari capture",
    "playwright chromium",
    "playwright firefox",
    "playwright webkit",
    "appium android",
    "chrome bridge",
    "tn3270",
])
def test_mcp_offers_mock_response_and_virtual_authenticator_only_where_supported(monkeypatch, build, mocking, passkey):
    driver = build(monkeypatch)
    assert runs_on(ActionKeyword.mock_response, driver.supports) is mocking
    assert runs_on(ActionKeyword.clear_mocks, driver.supports) is mocking
    assert runs_on(ActionKeyword.use_virtual_authenticator, driver.supports) is passkey
