"""Long Press and Drag reach the Appium server as W3C pointer actions: a finger on a phone, the mouse on a desktop."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import WebDriverException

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


@pytest.mark.parametrize(("capabilities", "gesture", "expected"), [
    pytest.param(
        ANDROID,
        "zoom",
        [
            ("touch", [move(480, 1800), DOWN, move(400, 1800, 400), UP]),
            ("touch", [move(520, 1800), DOWN, move(600, 1800, 400), UP]),
        ],
        id="Android zoom spreads outward",
    ),
    pytest.param(
        IOS,
        "zoom",
        [
            ("touch", [move(480, 1800), DOWN, move(400, 1800, 400), UP]),
            ("touch", [move(520, 1800), DOWN, move(600, 1800, 400), UP]),
        ],
        id="iOS zoom spreads outward",
    ),
    pytest.param(
        ANDROID,
        "pinch",
        [
            ("touch", [move(400, 1800), DOWN, move(480, 1800, 400), UP]),
            ("touch", [move(600, 1800), DOWN, move(520, 1800, 400), UP]),
        ],
        id="Android pinch closes inward",
    ),
    pytest.param(
        IOS,
        "pinch",
        [
            ("touch", [move(400, 1800), DOWN, move(480, 1800, 400), UP]),
            ("touch", [move(600, 1800), DOWN, move(520, 1800, 400), UP]),
        ],
        id="iOS pinch closes inward",
    ),
])
def test_pinch_and_zoom_send_dual_touch_w3c_actions(monkeypatch, capabilities, gesture, expected):
    server = AppiumServer(WINDOWS, page=PAGE)
    driver = started_driver(monkeypatch, server, capabilities)
    getattr(driver, gesture)(row(server, "Notes"), distance=200)
    assert gestures(server) == expected


@pytest.mark.parametrize(("gesture", "expected"), [
    pytest.param(
        "zoom_percentage",
        [
            ("touch", [move(480, 1000), DOWN, move(400, 1000, 400), UP]),
            ("touch", [move(520, 1000), DOWN, move(600, 1000, 400), UP]),
        ],
        id="zoom percentage",
    ),
    pytest.param(
        "pinch_percentage",
        [
            ("touch", [move(400, 1000), DOWN, move(480, 1000, 400), UP]),
            ("touch", [move(600, 1000), DOWN, move(520, 1000, 400), UP]),
        ],
        id="pinch percentage",
    ),
])
def test_pinch_and_zoom_percentage_center_on_window_area(monkeypatch, gesture, expected):
    server = AppiumServer(WINDOWS, page=PAGE)
    driver = started_driver(monkeypatch, server, ANDROID)
    getattr(driver, gesture)(50, 50, distance=200)
    assert gestures(server) == expected


@pytest.mark.parametrize("capabilities", [pytest.param(TIZEN, id="TV"), pytest.param(MAC, id="desktop")])
@pytest.mark.parametrize("method", ["pinch", "zoom", "pinch_percentage", "zoom_percentage"])
def test_non_mobile_platforms_reject_dual_touch_gestures(monkeypatch, capabilities, method):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, capabilities)
    assert driver.supports(method) is False
    args = (50, 50) if method.endswith("_percentage") else ((10, 10),)
    with pytest.raises(OpticsError) as refused:
        getattr(driver, method)(*args)
    assert refused.value.code == Code.E0105
    assert server.commands("actions") == []


def test_pinch_failure_clears_action_state_and_raises_e0401(monkeypatch):
    server = AppiumServer({"actions": WebDriverException("gesture failed")}, page=PAGE)
    driver, groceries = started_driver(monkeypatch, server, ANDROID), row(server, "Groceries")
    with pytest.raises(OpticsError) as refused:
        driver.pinch(groceries, distance=200)
    assert refused.value.code == Code.E0401
    assert [command for command, *_ in server.commands("actions", "clearActionState")] == ["actions", "clearActionState"]
