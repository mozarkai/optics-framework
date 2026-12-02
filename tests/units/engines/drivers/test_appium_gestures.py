import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.shop"}
MAC = {"platformName": "Mac", "appium:automationName": "Mac2", "appium:bundleId": "com.shop", "appium:appName": "Shop"}

LIST = (
    '<hierarchy rotation="0">'
    '<android.widget.TextView class="android.widget.TextView" text="Apples" bounds="[0,100][1000,200]"/>'
    '<android.widget.TextView class="android.widget.TextView" text="Milk" bounds="[0,500][1000,600]"/>'
    '<android.view.View class="android.view.View" content-desc="Map" bounds="[100,1000][900,1600]"/>'
    "</hierarchy>"
)


def _fingers(server):
    """Each pointer of the one W3C action sequence the server got, as (pointer type, actions)."""
    [(_, params)] = server.commands("actions")
    return [
        (source["parameters"]["pointerType"], source["actions"])
        for source in params["actions"] if source["type"] == "pointer"
    ]


def _path(actions):
    """Where a finger touches down and where it lifts, and how long it holds and moves in between."""
    moves = [(a["x"], a["y"]) for a in actions if a["type"] == "pointerMove"]
    pauses = [a["duration"] for a in actions if a["type"] == "pause"]
    durations = [a["duration"] for a in actions if a["type"] == "pointerMove"]
    kinds = [a["type"] for a in actions if a["type"] in ("pointerDown", "pointerUp")]
    assert kinds == ["pointerDown", "pointerUp"]
    return moves[0], moves[-1], pauses[0], durations[-1]


def _node(driver, text):
    return driver.get_driver().find_element(AppiumBy.XPATH, f"//*[@text='{text}' or @content-desc='{text}']")


@pytest.fixture
def server():
    return AppiumServer(page=LIST)


def test_long_press_holds_one_finger_on_the_element(monkeypatch, server):
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.long_press(_node(driver, "Apples"), 1.5)

    [(kind, actions)] = _fingers(server)
    assert kind == "touch"
    assert _path(actions)[:3] == ((500, 150), (500, 150), 1500)


def test_drag_picks_up_one_element_and_lifts_on_another(monkeypatch, server):
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.drag(_node(driver, "Apples"), (500, 550), 0.5, 2)

    [(_, actions)] = _fingers(server)
    assert _path(actions) == ((500, 150), (500, 550), 500, 2000)


@pytest.mark.parametrize("scale, start_gap, end_gap", [(2, 360, 720), (0.5, 720, 360)])
def test_pinch_moves_two_fingers_apart_or_together_about_the_element(monkeypatch, server, scale, start_gap, end_gap):
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.pinch(_node(driver, "Map"), scale)

    left, right = (_path(actions) for _, actions in _fingers(server))
    assert left[0][1] == right[0][1] == 1300
    assert (right[0][0] - left[0][0], right[1][0] - left[1][0]) == (start_gap, end_gap)
    assert (left[0][0] + right[0][0]) / 2 == 500


def test_pinch_with_no_room_for_two_fingers_fails_before_touching(monkeypatch, server):
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as raised:
        driver.pinch((5, 1000), 2)

    assert raised.value.code == Code.E0401
    assert server.commands("actions") == []


def test_a_desktop_app_long_presses_with_the_mouse_and_cannot_pinch(monkeypatch, server):
    server.answers["xa11y: listWindows"] = [{"bounds": {"x": 0, "y": 0, "width": 1200, "height": 800}, "active": True}]
    driver = started_driver(monkeypatch, server, MAC)

    driver.long_press((300, 200), 1)
    with pytest.raises(OpticsError) as raised:
        driver.pinch((300, 200), 2)

    assert [kind for kind, _ in _fingers(server)] == ["mouse"]
    assert raised.value.code == Code.E0105


def test_a_gesture_the_device_rejects_fails_the_step(monkeypatch, server):
    server.answers["actions"] = WebDriverException("pointer out of bounds")
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as raised:
        driver.drag((500, 150), (500, 5000), 0.5, 1)

    assert raised.value.code == Code.E0401
    assert "pointer out of bounds" in raised.value.message
