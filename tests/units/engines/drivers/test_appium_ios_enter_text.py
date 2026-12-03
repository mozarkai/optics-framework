"""Enter Text types where the keyboard focus is on iOS, and through 'mobile: type' on Android."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import NoSuchElementException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
FORM = '<hierarchy><f class="XCUIElementTypeTextField" bounds="[0,0][100,40]"/></hierarchy>'
TYPING = ("send_keys", "mobile: type", "mobile: keys", "press_keycode")


def test_ios_types_into_the_focused_field(monkeypatch):
    server = AppiumServer(page=FORM)
    server.answers["active_element"] = server.nodes(AppiumBy.XPATH, "//f")[0]
    started_driver(monkeypatch, server, IOS).enter_text("hello")
    assert server.commands(*TYPING) == [("send_keys", "[0,0][100,40]", "hello")]


def test_ios_waits_for_focus_to_follow_the_tap(monkeypatch):
    server = AppiumServer(page=FORM)
    field = server.nodes(AppiumBy.XPATH, "//f")[0]
    reads = []

    def active():
        reads.append(None)
        if len(reads) == 1:
            raise NoSuchElementException("No element is currently focused")
        return field

    server.answers["active_element"] = active
    started_driver(monkeypatch, server, IOS).enter_text("hello")
    assert len(reads) == 2
    assert server.commands(*TYPING) == [("send_keys", "[0,0][100,40]", "hello")]


def test_ios_keyboard_typing_fails_when_nothing_has_focus(monkeypatch):
    server = AppiumServer({"active_element": NoSuchElementException("No element is currently focused")}, page=FORM)
    driver = started_driver(monkeypatch, server, IOS)
    with pytest.raises(OpticsError) as caught:
        driver.enter_text_using_keyboard("hello")
    assert caught.value.code == Code.E0401
    assert server.commands(*TYPING) == []


def test_android_types_through_mobile_type(monkeypatch):
    server = AppiumServer()
    started_driver(monkeypatch, server, {"platformName": "Android", "appium:automationName": "UiAutomator2",
                                  "appium:appPackage": "in.app"}).enter_text("hello")
    assert server.commands(*TYPING) == [("mobile: type", {"text": "hello"})]
