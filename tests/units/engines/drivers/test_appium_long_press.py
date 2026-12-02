from appium.webdriver.common.appiumby import AppiumBy

from tests.units.fake_appium import AppiumServer, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
PAGE = (
    '<hierarchy><android.widget.Button class="android.widget.Button" '
    'text="Delete" bounds="[100,200][300,400]"/></hierarchy>'
)


def test_a_long_press_holds_the_middle_of_the_element(monkeypatch):
    server = AppiumServer(page=PAGE)
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.long_press_element(server.nodes(AppiumBy.XPATH, "//*[@text='Delete']")[0], 1500)

    assert server.commands("tap") == [("tap", [(200, 300)], 1500)]


def test_a_long_press_at_coordinates_keeps_its_duration(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.long_press_coordinates(120, 340, 700)

    assert server.commands("tap") == [("tap", [(120, 340)], 700)]


def test_a_desktop_long_press_uses_a_mouse_action(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, {
        "platformName": "Mac", "appium:automationName": "Mac2", "appium:appName": "Calculator",
    })

    driver.long_press_coordinates(120, 340, 700)

    actions = server.commands("actions")
    assert len(actions) == 1
    pointer = actions[0][1]["actions"][0]
    assert [(step["type"], step.get("duration")) for step in pointer["actions"]] == [
        ("pointerMove", 250), ("pointerDown", 0), ("pause", 700), ("pointerUp", 0),
    ]
