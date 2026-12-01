"""Flutter locators on a fake Appium server: the finder the driver receives, and what a native session does instead."""
import base64
import json

import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.common.utils import determine_element_type
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_flutter import AppiumFlutter
from tests.units.fake_appium import AppiumServer, started_driver

FLUTTER = {"platformName": "iOS", "appium:automationName": "Flutter", "appium:bundleId": "com.example.app"}
NATIVE = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.example.app"}


def present(finder, timeout=None):
    return finder


def flutter_server():
    return AppiumServer(
        page="not xml",
        answers={
            "flutter:waitFor": present,
            "flutter:waitForTappable": present,
            "getElementText": {"value": "3"},
        },
    )


def screen_of(monkeypatch, server, capabilities):
    driver = started_driver(monkeypatch, server, capabilities)
    source = AppiumFlutter(driver)
    return driver, StrategyManager(
        InstanceFallback([AppiumFindElement(driver), source]), None, None, annotate_assertions=False
    )


def finder_sent(server, script):
    sent = [entry for entry in server.log if entry[0] == script]
    assert sent, server.log
    return json.loads(base64.b64decode(sent[-1][1]))


def test_a_flutter_session_presses_types_clears_and_reads_a_widget_by_its_key(monkeypatch):
    server = flutter_server()
    driver, screen = screen_of(monkeypatch, server, FLUTTER)
    found = list(screen.locate("flutter:key=counter"))
    widget = found[0].value
    driver.press_element(widget, 1)
    driver.enter_text_element(widget, "ada")
    driver.clear_text_element(widget)
    assert driver.get_text_element(widget) == "3"
    assert finder_sent(server, "flutter:waitFor") == {
        "finderType": "ByValueKey", "keyValueString": "counter", "keyValueType": "String",
    }
    commands = [entry[0] for entry in server.log]
    assert "clickElement" in commands
    assert "sendKeysToElement" in commands
    assert "clear" in commands
    assert "getElementTagName" not in commands


@pytest.mark.parametrize(("locator", "payload"), [
    ("flutter:text=Pay", {"finderType": "ByText", "text": "Pay"}),
    ("Flutter:Type=TextField", {"finderType": "ByType", "type": "TextField"}),
    ("flutter:semantics=Email", {"finderType": "BySemanticsLabel", "isRegExp": False, "label": "Email"}),
    ("flutter:tooltip=Increment", {"finderType": "ByTooltipMessage", "text": "Increment"}),
    ("flutter:key=icon.png", {"finderType": "ByValueKey", "keyValueString": "icon.png", "keyValueType": "String"}),
])
def test_each_flutter_prefix_is_the_finder_the_driver_decodes(monkeypatch, locator, payload):
    server = flutter_server()
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    assert determine_element_type(locator) == "Flutter"
    assert list(screen.locate(locator))
    assert finder_sent(server, "flutter:waitFor") == payload


def test_a_visibility_check_waits_until_the_widget_can_be_tapped(monkeypatch):
    server = flutter_server()
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    assert screen.assert_visibility(["flutter:tooltip=Increment"], "Flutter", timeout=1)[0] is True
    assert finder_sent(server, "flutter:waitForTappable")["finderType"] == "ByTooltipMessage"


def test_plain_text_is_not_sent_to_the_flutter_driver(monkeypatch):
    server = AppiumServer(page='<hierarchy><b class="android.widget.Button" name="Submit" bounds="[0,0][10,10]"/></hierarchy>')
    _, screen = screen_of(monkeypatch, server, NATIVE)
    assert [type(result.value).__name__ for result in screen.locate("Submit")] == ["Element"]
    assert server.commands("flutter:waitFor", "flutter:waitForTappable") == []


@pytest.mark.parametrize(("locator", "capabilities", "said"), [
    ("flutter:nope=Pay", FLUTTER, "not a Flutter locator"),
    ("flutter:key=", FLUTTER, "not a Flutter locator"),
    ("flutter:key=counter", NATIVE, "automationName is Flutter"),
])
def test_a_flutter_locator_the_session_cannot_use_says_why(monkeypatch, locator, capabilities, said):
    server = flutter_server()
    _, screen = screen_of(monkeypatch, server, capabilities)
    found = screen.locate(locator)
    with pytest.raises(OpticsError) as caught:
        next(found)
    assert caught.value.code == Code.E0201
    assert said in caught.value.summary
    assert server.commands("flutter:waitFor") == []


def test_an_index_is_refused_because_a_flutter_finder_has_no_match_position(monkeypatch):
    server = flutter_server()
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    found = screen.locate("flutter:text=Pay", index=1)
    with pytest.raises(OpticsError) as caught:
        next(found)
    assert "index 1" in caught.value.summary
    assert server.commands("flutter:waitFor") == []


def test_a_server_without_the_flutter_driver_says_how_to_install_it(monkeypatch):
    server = flutter_server()
    server.answers["flutter:waitFor"] = WebDriverException("unknown command: flutter:waitFor")
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    found = screen.locate("flutter:key=counter")
    with pytest.raises(OpticsError) as caught:
        next(found)
    assert "appium-flutter-driver" in caught.value.hint


def test_a_presence_check_fails_when_the_widget_is_absent(monkeypatch):
    server = flutter_server()
    server.answers["flutter:waitFor"] = WebDriverException("widget is absent")
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    with pytest.raises(OpticsError) as caught:
        screen.assert_presence(["flutter:key=missing"], "Flutter", timeout=0)
    assert caught.value.code == Code.E0201
    assert "missing" in caught.value.summary


def test_a_missing_widget_is_not_on_the_screen(monkeypatch):
    server = flutter_server()
    server.answers["flutter:waitFor"] = WebDriverException("widget is absent")
    _, screen = screen_of(monkeypatch, server, FLUTTER)
    found = screen.locate("flutter:key=missing")
    with pytest.raises(OpticsError) as caught:
        next(found)
    assert caught.value.code == Code.E0201
    assert "missing" in caught.value.summary
