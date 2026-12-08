"""Press Keycode and Get Driver Session Id on Selenium: the key names Playwright takes, pressed as W3C key actions."""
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


def _driver(monkeypatch, platform="linux"):
    monkeypatch.setattr(selenium_driver, "ActionChains", Actions)
    driver = SeleniumDriver({"url": "http://localhost:4444/wd/hub", "capabilities": {"browserName": "chrome"}}, MagicMock())
    driver.driver = SimpleNamespace(session_id="b7c0ffee", capabilities={"platformName": platform})
    return driver


@pytest.mark.parametrize(("platform", "held"), [("linux", Keys.CONTROL), ("mac", Keys.META)])
def test_control_or_meta_holds_the_platforms_modifier(monkeypatch, platform, held):
    _driver(monkeypatch, platform).press_keycode("ControlOrMeta+a")

    assert Actions.done == [("down", held), ("press", "a"), ("up", held)]


def test_an_unknown_key_name_is_refused_with_the_names_to_use(monkeypatch):
    driver = _driver(monkeypatch)

    with pytest.raises(OpticsError) as refused:
        driver.press_keycode("Launch")

    assert refused.value.code == Code.E0403
    assert "ArrowDown" in refused.value.message


def test_the_session_id_is_the_webdrivers(monkeypatch):
    assert _driver(monkeypatch).get_driver_session_id() == "b7c0ffee"
