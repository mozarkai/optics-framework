"""Long Press and Drag reach the Appium server as W3C pointer actions: a finger on a phone, the mouse on a desktop."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import WebDriverException

from optics_framework.common.elementsource_interface import ScreenPoint
from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, appium_driver, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
MAC = {"platformName": "Mac", "appium:automationName": "Xa11y", "appium:app": "com.apple.Notes"}
TIZEN = {"platformName": "TizenTV", "appium:automationName": "TizenTV", "appium:appPackage": "in.app"}
PLATFORMS = [pytest.param(ANDROID, "touch", id="Android"), pytest.param(IOS, "touch", id="iOS"),
             pytest.param(MAC, "mouse", id="a desktop")]
# Notes reaches below the 2000-high window, so only its part on the screen, 1600-2000, is pressed.
PAGE = '<hierarchy><row text="Groceries" bounds="[0,400][1000,500]"/><row text="Notes" bounds="[0,1600][1000,2400]"/></hierarchy>'
WINDOWS = {"xa11y: listWindows": [{"name": "Notes", "active": True, "bounds": {"x": 0, "y": 0, "width": 1000, "height": 2000}}]}


def gestures(server):
    """Each pointer action sequence the server got: its pointer type and its actions."""
    return [(pointer["parameters"]["pointerType"], pointer["actions"])
            for _, payload in server.commands("actions") for pointer in payload["actions"]]


def move(x, y, ms=0):
    return {"type": "pointerMove", "duration": ms, "x": x, "y": y, "origin": "viewport"}


def pause(ms):
    return {"type": "pause", "duration": ms}


DOWN = {"type": "pointerDown", "duration": 0, "button": 0}
UP = {"type": "pointerUp", "duration": 0, "button": 0}


def row(server, text):
    return server.nodes(AppiumBy.XPATH, f"//*[@text='{text}']")[0]


@pytest.mark.parametrize(("capabilities", "pointer"), PLATFORMS)
def test_a_long_press_holds_the_middle_of_the_part_of_the_element_on_the_screen(monkeypatch, capabilities, pointer):
    server = AppiumServer(WINDOWS, page=PAGE)
    started_driver(monkeypatch, server, capabilities).long_press(row(server, "Notes"), 1.5)
    assert gestures(server) == [(pointer, [move(500, 1800), DOWN, pause(1500), UP])]


@pytest.mark.parametrize(("capabilities", "pointer", "hold"), [
    pytest.param(ANDROID, "touch", 1000, id="Android holds before it moves"),
    pytest.param(IOS, "touch", 1000, id="iOS holds before it moves"),
    pytest.param(MAC, "mouse", 0, id="a desktop moves at once"),
])
def test_a_drag_moves_the_pressed_pointer_from_the_element_to_a_point(monkeypatch, capabilities, pointer, hold):
    server = AppiumServer(WINDOWS, page=PAGE)
    started_driver(monkeypatch, server, capabilities).drag(row(server, "Groceries"), (500, 1800))
    assert gestures(server) == [(pointer, [move(500, 450), DOWN, pause(hold), move(500, 1800, 1000), pause(500), UP])]


def test_a_gesture_the_server_refuses_fails_the_step_and_lets_go_of_the_pointer(monkeypatch):
    server = AppiumServer({"actions": WebDriverException("An unknown server-side error occurred")}, page=PAGE)
    driver, groceries = started_driver(monkeypatch, server, ANDROID), row(server, "Groceries")
    with pytest.raises(OpticsError) as refused:
        driver.long_press(groceries, 1)
    assert refused.value.code == Code.E0401
    assert [command for command, *_ in server.commands("actions", "clearActionState")] == ["actions", "clearActionState"]


@pytest.mark.parametrize("gesture", [
    pytest.param(lambda driver: driver.long_press((10, 10), 1), id="long press"),
    pytest.param(lambda driver: driver.drag((10, 10), (10, 90)), id="drag"),
])
def test_a_tv_has_no_pointer_for_a_gesture(monkeypatch, gesture):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, TIZEN)
    with pytest.raises(OpticsError) as refused:
        gesture(driver)
    assert refused.value.code == Code.E0105
    assert (driver.supports("long_press"), driver.supports("drag"), server.commands("actions")) == (False, False, [])


def fingers(start, end, y=1800):
    """The two touch pointers of a W3C pinch: side by side through the middle, each from ``start`` to ``end`` px out,
    resting down first."""
    return [("touch", [move(500 + side * start, y), DOWN, pause(100), move(500 + side * end, y, 500), UP])
            for side in (-1, 1)]


# Notes shows 1000 x 400 px of itself, so the fingers stay in the 400 px square at its middle: 200 px each way.
@pytest.mark.parametrize(("capabilities", "zoom", "start", "end"), [
    pytest.param(ANDROID, "out", 100, 20, id="Android zooms out by bringing two fingers together"),
    pytest.param(IOS, "out", 100, 20, id="iOS zooms out by bringing two fingers together"),
    pytest.param(IOS, "in", 20, 100, id="iOS zooms in by spreading two fingers"),
])
def test_a_pinch_moves_two_fingers_across_the_middle_of_the_element(monkeypatch, capabilities, zoom, start, end):
    server = AppiumServer(page=PAGE)
    started_driver(monkeypatch, server, capabilities).pinch(row(server, "Notes"), zoom, 50)
    assert gestures(server) == fingers(start, end)


@pytest.mark.parametrize(("target", "area"), [
    pytest.param("Notes", {"left": 300, "top": 1600, "width": 400, "height": 400}, id="an element"),
    pytest.param((100, 1000), {"left": 0, "top": 900, "width": 200, "height": 200}, id="a point near the screen's edge"),
    pytest.param(ScreenPoint(500, 1000, bounds={"x": 400, "y": 950, "width": 200, "height": 100}),
                 {"left": 450, "top": 950, "width": 100, "height": 100}, id="a web element's point, inside its bounds"),
    pytest.param(ScreenPoint(500, 1000, bounds={"x": -500, "y": 0, "width": 2000, "height": 2000}),
                 {"left": 0, "top": 500, "width": 1000, "height": 1000}, id="a web element wider than the screen"),
    pytest.param(ScreenPoint(10, 1000, bounds={"x": -990, "y": 500, "width": 2000, "height": 1000}),
                 {"left": 0, "top": 500, "width": 1000, "height": 1000}, id="a web element mostly off the screen"),
])
def test_android_zooms_in_with_its_own_pinch_open_over_a_square_on_the_screen(monkeypatch, target, area):
    server = AppiumServer(page=PAGE)
    located = row(server, target) if isinstance(target, str) else target
    started_driver(monkeypatch, server, ANDROID).pinch(located, "in", 50)
    assert (server.commands("mobile: pinchOpenGesture"), gestures(server)) == (
        [("mobile: pinchOpenGesture", {**area, "percent": 0.5})], [])


@pytest.mark.parametrize("answers", [
    pytest.param({}, id="a point too close to the edge"),
    pytest.param({"mobile: pinchOpenGesture": WebDriverException("refused")}, id="a pinch the server refuses"),
])
def test_a_pinch_that_cannot_be_done_fails_the_step(monkeypatch, answers):
    server = AppiumServer(answers, page=PAGE)
    driver = started_driver(monkeypatch, server, ANDROID)
    with pytest.raises(OpticsError) as refused:
        driver.pinch((5, 1000) if not answers else (500, 1000), "in", 100)
    assert (refused.value.code, gestures(server)) == (Code.E0401, [])


@pytest.mark.parametrize("capabilities", [pytest.param(MAC, id="a desktop"), pytest.param(TIZEN, id="a TV")])
def test_only_a_phone_or_tablet_has_two_fingers_for_a_pinch(monkeypatch, capabilities):
    server = AppiumServer(WINDOWS)
    driver = appium_driver(monkeypatch, server, capabilities)
    with pytest.raises(OpticsError) as refused:
        driver.pinch((500, 500), "in", 50)
    assert (refused.value.code, driver.supports("pinch"), server.commands("actions")) == (Code.E0105, False, [])
