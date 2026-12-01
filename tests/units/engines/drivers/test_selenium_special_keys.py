"""What Selenium's text-entry methods send for ``<key>`` input."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("selenium")

from selenium.webdriver.common.keys import Keys  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.utils import SpecialKey  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402


def _driver():
    driver = SeleniumDriver.__new__(SeleniumDriver)
    element = MagicMock()
    driver.driver = SimpleNamespace(switch_to=SimpleNamespace(active_element=element))
    driver.event_sdk = MagicMock()
    return driver, element


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (SpecialKey.ENTER, Keys.ENTER),
        (SpecialKey.TAB, Keys.TAB),
        (SpecialKey.BACKSPACE, Keys.BACKSPACE),
        (SpecialKey.SPACE, Keys.SPACE),
        (SpecialKey.ESCAPE, Keys.ESCAPE),
    ],
)
def test_enter_text_sends_the_key_not_the_enum(key, expected):
    driver, element = _driver()

    driver.enter_text(key)

    element.send_keys.assert_called_once_with(expected)


def test_enter_text_element_sends_the_key_after_clearing():
    driver, element = _driver()

    driver.enter_text_element(element, SpecialKey.TAB)

    assert element.mock_calls[0] == ("clear", (), {})
    element.send_keys.assert_called_once_with(Keys.TAB)


def test_enter_text_using_keyboard_sends_the_key():
    driver, element = _driver()

    driver.enter_text_using_keyboard(SpecialKey.ENTER)

    element.send_keys.assert_called_once_with(Keys.ENTER)


def test_enter_text_still_types_plain_text():
    driver, element = _driver()

    driver.enter_text("hello")

    element.send_keys.assert_called_once_with("hello")


def test_enter_text_element_strips_a_sensitive_prefix():
    driver, element = _driver()

    driver.enter_text_element(element, "@:hunter2")

    element.send_keys.assert_called_once_with("hunter2")


def test_an_unsupported_special_key_is_refused():
    driver, _ = _driver()

    with pytest.raises(OpticsError) as excinfo:
        driver.enter_text(SpecialKey.F1)

    assert excinfo.value.code == Code.E0403
