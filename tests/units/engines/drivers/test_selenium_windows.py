"""Window enumeration tolerates tabs that close between WebDriver commands."""
import pytest
from selenium.common.exceptions import NoSuchWindowException, WebDriverException

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver


class Windows:
    def __init__(self, race):
        self.race, self.current = race, "main"
        self.handles = ["main", "popup"]
        self.switch_to = self

    @property
    def current_window_handle(self):
        return self.current

    @property
    def window_handles(self):
        return list(self.handles)

    def window(self, handle):
        if self.race == "popup-at-switch" and handle == "popup" and handle in self.handles:
            self.handles.remove(handle)
        if handle not in self.handles:
            raise NoSuchWindowException("the tab closed")
        self.current = handle

    @property
    def title(self):
        if (self.race == "popup-at-title" and self.current == "popup") or (self.race == "main-at-title" and self.current == "main"):
            self.handles.remove(self.current)
            raise NoSuchWindowException("the tab closed")
        if self.race == "transport-error" and self.current == "popup":
            raise WebDriverException("title transport failed")
        return {"main": "Main", "popup": "Popup"}[self.current]


def driver_for(browser):
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.driver = browser
    return driver


@pytest.mark.parametrize(("race", "titles", "current"), [
    ("none", ["Main", "Popup"], "main"),
    ("popup-at-switch", ["Main"], "main"),
    ("popup-at-title", ["Main"], "main"),
    ("main-at-title", ["Popup"], "popup"),
])
def test_listing_windows_skips_closed_handles_and_restores_a_surviving_selection(race, titles, current):
    browser = Windows(race)
    assert driver_for(browser).window_titles() == titles
    assert browser.current == current


def test_a_transport_failure_still_propagates_and_restores_the_original_window():
    browser = Windows("transport-error")
    driver = driver_for(browser)
    with pytest.raises(WebDriverException, match="title transport failed"):
        driver.window_titles()
    assert browser.current == "main"
