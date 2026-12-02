"""Long press and drag reach a phone as one W3C touch sequence; a desktop session refuses them."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, appium_driver, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
MAC = {"platformName": "Mac", "automationName": "Xa11y", "app": "com.apple.calculator"}
LIST = '<hierarchy><row bounds="[0,100][200,200]"/></hierarchy>'


def _touches(server):
    (_, sent), = server.commands("actions")
    finger, = sent["actions"]
    assert finger["parameters"] == {"pointerType": "touch"}
    return [(a["type"], a.get("x"), a.get("y"), a.get("duration")) for a in finger["actions"]]


@pytest.mark.parametrize("capabilities", [ANDROID, IOS])
def test_gestures_send_one_touch_sequence_from_the_element_centre(monkeypatch, capabilities):
    server = AppiumServer(page=LIST)
    driver = started_driver(monkeypatch, server, capabilities)
    row = server.nodes(AppiumBy.XPATH, "//row")[0]

    driver.long_press(row, 1500)
    held = _touches(server)
    server.log.clear()
    driver.drag(row, (100, 900), 700)

    assert held == [
        ("pointerMove", 100, 150, 0), ("pointerDown", None, None, 0), ("pause", None, None, 1500), ("pointerUp", None, None, 0),
    ]
    assert _touches(server) == [
        ("pointerMove", 100, 150, 0), ("pointerDown", None, None, 0), ("pause", None, None, 800),
        ("pointerMove", 100, 900, 700), ("pause", None, None, 200), ("pointerUp", None, None, 0),
    ]


@pytest.mark.parametrize("gesture", [lambda d: d.long_press((10, 10), 500), lambda d: d.drag((10, 10), (50, 50), 500)])
def test_a_desktop_session_refuses_touch_gestures(monkeypatch, gesture):
    server = AppiumServer()
    driver = appium_driver(monkeypatch, server, MAC)
    with pytest.raises(OpticsError) as caught:
        gesture(driver)
    assert caught.value.code == Code.E0105
    assert server.commands("actions") == []
