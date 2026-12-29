"""The text Get Text and Assert Text read from an element: iOS has no "text" attribute, Android does."""
import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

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
    pytest.param(SAFARI, DeviceElement("", {"value": "standard_user"}), "standard_user", id="a field of a Safari page"),
    pytest.param(SAFARI, DeviceElement("", {"value": None}), "", id="an empty element of a Safari page"),
    pytest.param(ANDROID, DeviceElement("not asked for", {"text": "Total"}), "Total", id="an Android element"),
])
def test_text_of_an_element(monkeypatch, capabilities, element, expected):
    assert started_driver(monkeypatch, AppiumServer(), capabilities).get_text_element(element) == expected


def test_an_element_with_no_text_at_all(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), IOS)
    element = DeviceElement(None, {})
    with pytest.raises(OpticsError) as caught:
        driver.get_text_element(element)
    assert caught.value.code == Code.E0401
