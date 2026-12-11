"""Unsupported actions on SeleniumDriver are excluded from MCP keyword discovery."""
from unittest.mock import MagicMock

from optics_framework.common.agent_core import runs_on
from optics_framework.engines.drivers.selenium import SeleniumDriver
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
        )
        assert all(not runs_on(keyword, driver.supports) for keyword in excluded)
        assert runs_on(built.app_management.get_driver_session_id, driver.supports)
        assert driver.get_driver_session_id() is None
        driver.driver = MagicMock(session_id="browser-session")
        assert driver.get_driver_session_id() == "browser-session"
