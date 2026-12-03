"""Pinch zooms on Appium: UiAutomator2 pinch gestures on Android, two-pointer W3C actions on iOS."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, appium_driver, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
MAC = {"platformName": "Mac", "automationName": "Xa11y", "app": "com.apple.calculator"}
PHOTO = '<hierarchy><f class="android.widget.ImageView" bounds="[0,0][100,40]"/></hierarchy>'
PINCHES = ("mobile: pinchOpenGesture", "mobile: pinchCloseGesture", "actions")


def _photo(server):
    element = server.nodes(AppiumBy.XPATH, "//f")[0]
    element.id = "el-1"
    return element


def _finger_moves(server):
    _, payload = server.commands("actions")[0]
    return {
        device["id"]: [(move["x"], move["y"]) for move in device["actions"] if move["type"] == "pointerMove"]
        for device in payload["actions"]
    }


def test_android_pinch_out_on_an_element_opens_the_gesture(monkeypatch):
    server = AppiumServer(page=PHOTO)
    started_driver(monkeypatch, server, ANDROID).pinch_element(_photo(server), "out", 50)
    assert server.commands(*PINCHES) == [("mobile: pinchOpenGesture", {"percent": 0.5, "elementId": "el-1"})]


def test_android_pinch_in_on_an_element_closes_the_gesture(monkeypatch):
    server = AppiumServer(page=PHOTO)
    started_driver(monkeypatch, server, ANDROID).pinch_element(_photo(server), "in", 75)
    assert server.commands(*PINCHES) == [("mobile: pinchCloseGesture", {"percent": 0.75, "elementId": "el-1"})]


def test_android_pinch_at_a_point_gestures_over_a_square_around_it(monkeypatch):
    server = AppiumServer()
    started_driver(monkeypatch, server, ANDROID).pinch(500, 1000, "out", 50)
    assert server.commands(*PINCHES) == [("mobile: pinchOpenGesture", {
        "percent": 0.5, "left": 0, "top": 500, "width": 1000, "height": 1000})]


def test_android_pinch_near_an_edge_stays_centred_on_the_point(monkeypatch):
    server = AppiumServer()
    started_driver(monkeypatch, server, ANDROID).pinch(100, 1000, "out", 50)
    assert server.commands(*PINCHES) == [("mobile: pinchOpenGesture", {
        "percent": 0.5, "left": 0, "top": 900, "width": 200, "height": 200})]


def test_ios_pinch_near_an_edge_stays_centred_on_the_point(monkeypatch):
    server = AppiumServer()
    started_driver(monkeypatch, server, IOS).pinch(100, 1000, "out", 50)
    assert _finger_moves(server) == {"finger1": [(90, 1000), (50, 1000)], "finger2": [(110, 1000), (150, 1000)]}


def test_a_failed_android_pinch_is_reported_instead_of_passing_silently(monkeypatch):
    server = AppiumServer(answers={"mobile: pinchOpenGesture": RuntimeError("gesture rejected")})
    driver = started_driver(monkeypatch, server, ANDROID)
    with pytest.raises(OpticsError) as failure:
        driver.pinch(500, 1000, "out", 50)
    assert failure.value.code == Code.E0401


def test_ios_pinch_out_on_an_element_spreads_two_fingers_from_its_centre(monkeypatch):
    server = AppiumServer(page=PHOTO)
    started_driver(monkeypatch, server, IOS).pinch_element(_photo(server), "out", 50)
    assert _finger_moves(server) == {"finger1": [(48, 20), (40, 20)], "finger2": [(52, 20), (60, 20)]}


def test_ios_pinch_in_on_an_element_brings_two_fingers_together(monkeypatch):
    server = AppiumServer(page=PHOTO)
    started_driver(monkeypatch, server, IOS).pinch_element(_photo(server), "in", 50)
    assert _finger_moves(server) == {"finger1": [(40, 20), (48, 20)], "finger2": [(60, 20), (52, 20)]}


def test_ios_pinch_at_a_point_spreads_two_fingers_from_it(monkeypatch):
    server = AppiumServer()
    started_driver(monkeypatch, server, IOS).pinch(500, 1000, "out", 50)
    assert _finger_moves(server) == {"finger1": [(450, 1000), (250, 1000)], "finger2": [(550, 1000), (750, 1000)]}


def test_a_direction_that_is_neither_in_nor_out_sends_no_gesture(monkeypatch):
    server = AppiumServer(page=PHOTO)
    started_driver(monkeypatch, server, ANDROID).pinch_element(_photo(server), "sideways", 50)
    assert server.commands(*PINCHES) == []


def test_a_desktop_session_refuses_to_pinch(monkeypatch):
    driver = appium_driver(monkeypatch, AppiumServer(), MAC)
    with pytest.raises(OpticsError) as caught:
        driver.pinch(10, 10, "out", 50)
    assert caught.value.code == Code.E0105


@pytest.mark.parametrize(("capabilities", "supported"), [(ANDROID, True), (IOS, True), (MAC, False)])
def test_pinch_is_offered_only_where_it_can_run(monkeypatch, capabilities, supported):
    driver = appium_driver(monkeypatch, AppiumServer(), capabilities)
    assert driver.supports("pinch") is supported
    assert driver.supports("pinch_element") is supported
