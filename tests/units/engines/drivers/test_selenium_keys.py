"""Press Keycode and Get Driver Session Id on Selenium: the key names the web drivers share, pressed as W3C key actions
that hold each modifier of a chord."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import WebDriverException  # noqa: E402
from selenium.webdriver.common.keys import Keys  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers import selenium as selenium_driver  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box


class Actions:
    """ActionChains that keeps the keys it was asked to press, in order."""

    done: list = []
    fails = False

    def __init__(self, driver):
        self.steps = []
        self.w3c_actions = self

    def key_down(self, key):
        self.steps.append(("down", key))
        return self

    def key_up(self, key):
        self.steps.append(("up", key))
        return self

    def send_keys(self, key):
        self.steps.append(("press", key))
        return self

    def perform(self):
        Actions.done = self.steps
        if Actions.fails:
            raise WebDriverException("the page went away")

    def clear_actions(self):
        Actions.done = [*Actions.done, "released"]


def _driver(monkeypatch, platform="mac"):
    monkeypatch.setattr(selenium_driver, "ActionChains", Actions)
    driver = SeleniumDriver({"url": "http://localhost:4444/wd/hub", "capabilities": {"browserName": "chrome"}}, MagicMock())
    driver.driver = SimpleNamespace(session_id="b7c0ffee", current_url="about:blank", capabilities={"platformName": platform})
    return driver


@pytest.mark.parametrize(("keycode", "pressed"), [
    ("cmd+shift+z", [("down", Keys.META), ("down", Keys.SHIFT), ("press", "z"), ("up", Keys.SHIFT), ("up", Keys.META)]),
    ("<esc>", [("press", Keys.ESCAPE)]),
    ("+", [("press", "+")]),
    ("Control++", [("down", Keys.CONTROL), ("press", "+"), ("up", Keys.CONTROL)]),
    ("ControlLeft+KeyA", [("down", Keys.CONTROL), ("press", "a"), ("up", Keys.CONTROL)]),
    ("Digit1", [("press", "1")]),
], ids=["a chord holds its modifiers in order", "a named key", "a plus sign alone", "a plus sign in a chord", "key codes", "a digit code"])
def test_a_key_is_pressed_as_its_web_name_says(monkeypatch, keycode, pressed):
    _driver(monkeypatch).press_keycode(keycode)

    assert Actions.done == pressed


@pytest.mark.parametrize(("platform", "modifier"), [("mac", Keys.META), ("linux", Keys.CONTROL)])
def test_control_or_meta_is_the_platforms_shortcut_key(monkeypatch, platform, modifier):
    _driver(monkeypatch, platform).press_keycode("ControlOrMeta+a")

    assert Actions.done == [("down", modifier), ("press", "a"), ("up", modifier)]


def test_a_chord_that_fails_lets_go_of_the_keys_it_held(monkeypatch):
    monkeypatch.setattr(Actions, "fails", True)
    driver = _driver(monkeypatch)

    with pytest.raises(OpticsError) as failed:
        driver.press_keycode("ctrl+a")

    assert (failed.value.code, Actions.done[-1]) == (Code.E0401, "released")


@pytest.mark.parametrize(("keycode", "named"), [("Launch", "Unknown key 'Launch'"), ("ctrl+", "Unknown key 'ctrl+'"), ("hyper+a", "Unknown modifier 'hyper'")])
def test_an_unknown_name_is_refused_before_anything_is_pressed(monkeypatch, keycode, named):
    Actions.done = []
    driver = _driver(monkeypatch)

    with pytest.raises(OpticsError) as refused:
        driver.press_keycode(keycode)

    assert refused.value.code == Code.E0403
    assert named in refused.value.message
    assert Actions.done == []


def test_the_session_id_is_the_webdrivers(monkeypatch):
    assert _driver(monkeypatch).get_driver_session_id() == "b7c0ffee"
