"""Press Keycode and Get Driver Session Id on Selenium: the key names the web drivers share, pressed as W3C key actions
that hold each modifier of a chord."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("selenium")

from selenium.webdriver.common.keys import Keys  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers import selenium as selenium_driver  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box


class Actions:
    """ActionChains that keeps the keys it was asked to press, in order."""

    done: list = []

    def __init__(self, driver):
        self.steps = []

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


def _driver(monkeypatch):
    monkeypatch.setattr(selenium_driver, "ActionChains", Actions)
    driver = SeleniumDriver({"url": "http://localhost:4444/wd/hub", "capabilities": {"browserName": "chrome"}}, MagicMock())
    driver.driver = SimpleNamespace(session_id="b7c0ffee", current_url="about:blank")
    return driver


@pytest.mark.parametrize(("keycode", "pressed"), [
    ("cmd+shift+z", [("down", Keys.META), ("down", Keys.SHIFT), ("press", "z"), ("up", Keys.SHIFT), ("up", Keys.META)]),
    ("<esc>", [("press", Keys.ESCAPE)]),
    ("+", [("press", "+")]),
], ids=["a chord holds its modifiers in order", "a named key", "a plus sign alone"])
def test_a_key_is_pressed_as_its_web_name_says(monkeypatch, keycode, pressed):
    _driver(monkeypatch).press_keycode(keycode)

    assert Actions.done == pressed


@pytest.mark.parametrize(("keycode", "named"), [("Launch", "Unknown key 'Launch'"), ("hyper+a", "Unknown modifier 'hyper'")])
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
