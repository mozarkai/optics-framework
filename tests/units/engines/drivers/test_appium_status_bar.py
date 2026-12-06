"""Where Appium says a phone's status bar is: Android's system bars, iOS's screen info; none on a desktop, or when the query fails."""

import pytest
from selenium.common.exceptions import WebDriverException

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
# What UiAutomator2 answered on a Galaxy S25 Ultra at 1440x3120.
SYSTEM_BARS = {
    "statusBar": {"visible": True, "x": 0, "y": 0, "width": 1440, "height": 128},
    "navigationBar": {"visible": True, "x": 0, "y": 2940, "width": 1440, "height": 180},
}


def test_android_reads_the_status_bar_from_the_system_bars(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer({"mobile: getSystemBars": SYSTEM_BARS}), ANDROID)

    assert driver.status_bar() == {"x": 0, "y": 0, "width": 1440, "height": 128}


def test_ios_takes_the_status_bar_size_from_the_screen_info(monkeypatch):
    server = AppiumServer({"mobile: deviceScreenInfo": {"statusBarSize": {"width": 390, "height": 47}, "scale": 3}})
    driver = started_driver(monkeypatch, server, IOS)

    assert driver.status_bar() == {"x": 0, "y": 0, "width": 390, "height": 47}


@pytest.mark.parametrize(
    ("capabilities", "answers"),
    [
        pytest.param(ANDROID, {"mobile: getSystemBars": {"statusBar": {**SYSTEM_BARS["statusBar"], "visible": False}}},
                     id="hidden, as over a full-screen video"),
        pytest.param(ANDROID, {"mobile: getSystemBars": WebDriverException("unknown method")}, id="a failed query"),
        pytest.param(ANDROID, {"mobile: getSystemBars": {}}, id="no status bar in the answer"),
        pytest.param(IOS, {"mobile: deviceScreenInfo": {"statusBarSize": {"width": 0, "height": 0}}}, id="an empty bar"),
        pytest.param(MAC, {}, id="a desktop"),
    ],
)
def test_no_status_bar_is_reported(monkeypatch, capabilities, answers):
    driver = started_driver(monkeypatch, AppiumServer(answers), capabilities)

    assert driver.status_bar() is None
