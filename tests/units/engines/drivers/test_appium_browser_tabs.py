"""Chrome's tabs on Android through Get Window Titles, Switch Window and Close Window: titles come from the DevTools
target list, since reading one by switching would bring each tab to the front."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.android.chrome",
           "appium:appActivity": ".Main"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
TOOLS, HELP = "http://localhost:8000/tools.html", "http://localhost:8000/help.html"
TARGETS = [
    {"targetId": "tab-help", "type": "page", "title": "Help center", "url": HELP},
    {"targetId": "worker", "type": "service_worker", "title": "Service worker", "url": HELP},
    {"targetId": "tab-tools", "type": "page", "title": "Tools", "url": TOOLS},
    {"targetId": "tab-mail", "type": "page", "title": "Inbox", "url": "https://mail.example/"},
]


def _chrome(monkeypatch):
    server = AppiumServer(answers={
        "mobile: getContexts": [{"webviewName": "CHROMIUM", "pages": [{"url": TOOLS}], "info": {"Android-Package": "com.android.chrome"}}],
        "current_package": "com.android.chrome",
        "window_handles": ["tab-help", "tab-tools", "tab-mail"],
        "current_window_handle": "tab-tools",
        "opticsExecuteCdp": {"value": {"targetInfos": TARGETS}},
    })
    return server, started_driver(monkeypatch, server, ANDROID)


def test_window_titles_list_the_tabs_in_use_first_without_switching_to_any(monkeypatch):
    server, driver = _chrome(monkeypatch)

    assert driver.window_titles() == ["Tools", "Help center", "Inbox"]
    assert server.commands("window", "close") == []


def test_switch_window_brings_the_titled_tab_forward(monkeypatch):
    server, driver = _chrome(monkeypatch)

    driver.switch_window("Help center")

    assert server.commands("window") == [("window", "tab-help")]


@pytest.mark.parametrize(("title", "expected"), [
    ("Help center", [("window", "tab-help"), ("close",), ("window", "tab-tools")]),
    (None, [("window", "tab-tools"), ("close",)]),
], ids=["a titled tab, then back to the one in use", "the tab in use"])
def test_close_window_closes_a_tab(monkeypatch, title, expected):
    server, driver = _chrome(monkeypatch)

    driver.close_window(title)

    assert server.commands("window", "close") == expected


def test_a_title_no_tab_shows_is_not_found(monkeypatch):
    _, driver = _chrome(monkeypatch)

    with pytest.raises(OpticsError) as missed:
        driver.switch_window("Orders")

    assert missed.value.code == Code.E0201


def test_ios_still_refuses_window_keywords(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), IOS)

    with pytest.raises(OpticsError) as refused:
        driver.window_titles()

    assert refused.value.code == Code.E0105
