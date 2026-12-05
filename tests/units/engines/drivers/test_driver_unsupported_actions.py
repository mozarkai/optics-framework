"""Unsupported actions on SeleniumDriver and Playwright report E0105 and supports() is False."""
from unittest.mock import MagicMock

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.agent_core import runs_on
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.engines.drivers.selenium import SeleniumDriver
from tests.units.fake_appium import AppiumServer, started_driver
from tests.units.fakes import Node, Phone, phone_keywords

_SELENIUM_CONFIG = {
    "url": "http://localhost:4444/wd/hub",
    "capabilities": {"browserName": "chrome"},
}

_SELENIUM_UNSUPPORTED_CALLS = (
    pytest.param("get_app_version", lambda d: d.get_app_version(), id="get_app_version"),
    pytest.param("press_keycode", lambda d: d.press_keycode("ENTER"), id="press_keycode"),
    pytest.param("swipe", lambda d: d.swipe(10, 20, "right", 50), id="swipe"),
    pytest.param("swipe_percentage", lambda d: d.swipe_percentage(10, 20, "right", 50), id="swipe_percentage"),
    pytest.param("swipe_element", lambda d: d.swipe_element(object(), "right", 50), id="swipe_element"),
    pytest.param("get_driver_session_id", lambda d: d.get_driver_session_id(), id="get_driver_session_id"),
)


def _make_selenium_driver() -> SeleniumDriver:
    return SeleniumDriver(config=_SELENIUM_CONFIG, event_sdk=MagicMock())


class TestSeleniumUnsupportedCapabilities:
    @pytest.mark.parametrize(("capability", "invoke"), _SELENIUM_UNSUPPORTED_CALLS)
    def test_unsupported_method_reports_false_and_raises_e0105(self, capability, invoke):
        driver = _make_selenium_driver()
        assert driver.supports(capability) is False
        with pytest.raises(OpticsError) as raised:
            invoke(driver)
        assert raised.value.code == Code.E0105

    def test_supported_actions_still_report_true(self):
        driver = _make_selenium_driver()
        assert driver.supports("press_element") is True
        assert driver.supports("scroll") is True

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

    def test_swipe_from_element_fails_fast_with_e0105_without_self_heal(self, tmp_path):
        llm = MagicMock()
        built = phone_keywords(Phone((Node("Card", (60, 80)),)), tmp_path, llm=llm)
        action = built.action_keyword
        action.driver = InstanceFallback([_make_selenium_driver()])
        with pytest.raises(OpticsError) as raised:
            action.swipe_from_element("Card", "left", "100")
        assert raised.value.code == Code.E0105
        assert llm.mock_calls == []


def test_playwright_force_terminate_app_reports_false_and_raises_e0105():
    pytest.importorskip("playwright")
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright(config={"capabilities": {"browserName": "chromium"}}, event_sdk=MagicMock())
    assert driver.supports("force_terminate_app") is False
    with pytest.raises(OpticsError) as raised:
        driver.force_terminate_app("app")
    assert raised.value.code == Code.E0105


def _selenium(browser):
    return lambda monkeypatch: SeleniumDriver({"capabilities": {"browserName": browser}}, event_sdk=MagicMock())


def _playwright(browser):
    def build(monkeypatch):
        playwright = pytest.importorskip("optics_framework.engines.drivers.playwright")
        return playwright.Playwright({"capabilities": {"browser": browser}}, event_sdk=MagicMock())
    return build


def _appium(platform, **capabilities):
    return lambda monkeypatch: started_driver(monkeypatch, AppiumServer(), {"platformName": platform, **capabilities})


@pytest.mark.parametrize(("build", "offered"), [
    (_selenium("chrome"), True), (_selenium("firefox"), False),
    (_playwright("chromium"), True), (_playwright("firefox"), True), (_playwright("webkit"), True),
    (_appium("Android"), True), (_appium("iOS"), False), (_appium("Mac", **{"appium:app": "com.apple.TextEdit"}), False),
], ids=["selenium chrome", "selenium firefox", "playwright chromium", "playwright firefox", "playwright webkit",
        "appium android", "appium ios", "appium mac"])
def test_mcp_offers_set_network_only_where_the_driver_can_cut_the_network(monkeypatch, build, offered):
    assert runs_on(ActionKeyword.set_network, build(monkeypatch).supports) is offered
