"""The text Get Text and Assert Text read from an element: iOS has no "text" attribute, Android does."""
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.utils import TEXT_OR_VALUE_JS
from tests.units.fake_appium import AppiumServer, started_driver
from tests.units.fakes import Phone, phone_keywords

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
SAFARI = {"platformName": "iOS", "appium:automationName": "XCUITest", "browserName": "Safari"}


class DeviceElement:
    """An element whose platform answers only ``attributes`` and raises for any other, as XCUITest does."""

    def __init__(self, text, attributes):
        self.text, self.attributes = text, attributes

    def get_attribute(self, name):
        if name not in self.attributes:
            raise WebDriverException(f"The attribute '{name}' is unknown")
        return self.attributes[name]


@pytest.mark.parametrize(("capabilities", "element", "expected"), [
    pytest.param(IOS, DeviceElement("Settings", {"value": None}), "Settings", id="an iPhone label"),
    pytest.param(IOS, DeviceElement("wifi", {"value": "wifi"}), "wifi", id="an iPhone field"),
    pytest.param(IOS, DeviceElement("", {"value": "1"}), "", id="an iPhone element with no text"),
    pytest.param(IOS, DeviceElement(None, {"value": "0.5"}), "0.5", id="an iPhone element with only a value"),
    pytest.param(ANDROID, DeviceElement("not asked for", {"text": "Total"}), "Total", id="an Android element"),
])
def test_text_of_an_element(monkeypatch, capabilities, element, expected):
    assert started_driver(monkeypatch, AppiumServer(), capabilities).get_text_element(element) == expected


@pytest.mark.parametrize(("element", "shown"), [
    pytest.param(DeviceElement("United States\nIndia", {"value": "in"}), "in", id="a dropdown"),
    pytest.param(DeviceElement("old", {"value": "typed"}), "typed", id="a text area"),
    pytest.param(DeviceElement("", {"value": None}), "", id="an empty element"),
])
def test_text_on_a_safari_page_is_read_in_the_page(monkeypatch, element, shown):
    server = AppiumServer({"page script": lambda script, target: shown if target is element and TEXT_OR_VALUE_JS in script else None})
    assert started_driver(monkeypatch, server, SAFARI).get_text_element(element) == shown


def test_assert_text_on_an_iphone(monkeypatch, tmp_path):
    verifier = phone_keywords(Phone([]), tmp_path).verifier
    verifier.driver = started_driver(monkeypatch, AppiumServer(), IOS)
    located = SimpleNamespace(value=DeviceElement("Settings", {"value": None}))
    verifier.strategy_manager = SimpleNamespace(
        assert_presence=lambda *_, **__: True, locate=lambda _: iter([located]), count_matches=lambda *_: 1)
    verifier.assert_text("title", "Settings", timeout="0")
    with pytest.raises(OpticsError, match="shows 'Settings' but expected 'Wi-Fi'"):
        verifier.assert_text("title", "Wi-Fi", timeout="0")


def test_an_element_with_no_text_at_all(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), IOS)
    element = DeviceElement(None, {})
    with pytest.raises(OpticsError) as caught:
        driver.get_text_element(element)
    assert caught.value.code == Code.E0401
