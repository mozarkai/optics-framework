"""A press on a control that stays disabled ends at the element timeout and counts as nothing sent to the page."""
import time

import pytest

pytest.importorskip("selenium")

from optics_framework.common.error import NotActed  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box


class Events:
    def get_current_time_for_events(self):
        return 0


class Button:
    """A button the page enables ``after_s`` seconds from now."""

    def __init__(self, after_s):
        self.enabled_at, self.clicked = time.monotonic() + after_s, False

    def get_attribute(self, name):
        return None

    def is_enabled(self):
        return time.monotonic() >= self.enabled_at

    def click(self):
        self.clicked = True


def test_a_button_enabled_after_the_timeout_is_not_pressed():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome", "element_timeout_ms": 50}}, event_sdk=Events())
    button = Button(after_s=0.15)

    with pytest.raises(NotActed, match="stayed disabled"):
        driver.press_element(button)

    assert button.clicked is False
