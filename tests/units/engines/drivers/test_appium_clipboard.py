"""Clipboard get/set on Appium Android and iOS; desktop and missing drivers refuse with E0105."""

import pytest
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "in.app",
    "appium:appActivity": ".Main",
}
IOS = {
    "platformName": "iOS",
    "appium:automationName": "XCUITest",
    "appium:bundleId": "in.app",
}
MAC = {
    "platformName": "Mac",
    "appium:automationName": "Mac2",
    "appium:bundleId": "com.apple.TextEdit",
    "appium:appName": "TextEdit",
}


@pytest.mark.parametrize("capabilities", [ANDROID, IOS], ids=["android", "ios"])
def test_mobile_session_reads_and_writes_clipboard_text(monkeypatch, capabilities):
    server = AppiumServer({"get_clipboard_text": "REF-42", "set_clipboard_text": None})
    driver = started_driver(monkeypatch, server, capabilities)

    assert driver.get_clipboard_text() == "REF-42"
    driver.set_clipboard_text("WELCOME2026")

    assert server.commands("get_clipboard_text") == [("get_clipboard_text",)]
    assert server.commands("set_clipboard_text") == [
        ("set_clipboard_text", "WELCOME2026", None)
    ]


def test_desktop_session_refuses_clipboard_keywords(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), MAC)

    with pytest.raises(OpticsError) as reading:
        driver.get_clipboard_text()
    with pytest.raises(OpticsError) as writing:
        driver.set_clipboard_text("nope")

    assert reading.value.code == Code.E0105
    assert writing.value.code == Code.E0105
    assert "get_clipboard_text" in str(reading.value)
    assert "set_clipboard_text" in str(writing.value)


def test_clipboard_driver_errors_become_e0401(monkeypatch):
    server = AppiumServer(
        {
            "get_clipboard_text": WebDriverException("clipboard locked"),
            "set_clipboard_text": WebDriverException("clipboard locked"),
        }
    )
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as reading:
        driver.get_clipboard_text()
    with pytest.raises(OpticsError) as writing:
        driver.set_clipboard_text("x")

    assert reading.value.code == Code.E0401
    assert writing.value.code == Code.E0401
    assert "Could not read the clipboard" in str(reading.value)
    assert "Could not set the clipboard" in str(writing.value)


def test_a_dead_appium_session_surfaces_as_e0106_from_clipboard(monkeypatch):
    server = AppiumServer(
        {
            "get_clipboard_text": InvalidSessionIdException("A session is either terminated or not started"),
            "set_clipboard_text": InvalidSessionIdException("A session is either terminated or not started"),
        }
    )
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as reading:
        driver.get_clipboard_text()
    with pytest.raises(OpticsError) as writing:
        driver.set_clipboard_text("x")

    assert reading.value.code == Code.E0106
    assert writing.value.code == Code.E0106
