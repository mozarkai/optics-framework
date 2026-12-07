"""The point a Selenium popup rule taps."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import StaleElementReferenceException  # noqa: E402

from optics_framework.engines.drivers import selenium_locator  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402


def test_a_button_redrawn_during_the_check_is_left_to_the_locate_path(monkeypatch):
    def redrawn(*args, **kwargs):
        raise StaleElementReferenceException("the page redrew")

    monkeypatch.setattr(selenium_locator, "find", redrawn)

    assert SeleniumDriver._popup_point(object.__new__(SeleniumDriver), "Accept") is None
