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
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=MagicMock())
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
        (SpecialKey.LEFT, Keys.ARROW_LEFT),
        (SpecialKey.RIGHT, Keys.ARROW_RIGHT),
        (SpecialKey.UP, Keys.ARROW_UP),
        (SpecialKey.DOWN, Keys.ARROW_DOWN),
        (SpecialKey.INSERT, Keys.INSERT),
        (SpecialKey.DELETE, Keys.DELETE),
        (SpecialKey.HOME, Keys.HOME),
        (SpecialKey.END, Keys.END),
        (SpecialKey.PAGE_UP, Keys.PAGE_UP),
        (SpecialKey.PAGE_DOWN, Keys.PAGE_DOWN),
        (SpecialKey.F1, Keys.F1),
        (SpecialKey.F12, Keys.F12),
    ],
)
def test_enter_text_sends_the_key_not_the_enum(key, expected):
    driver, element = _driver()

    driver.enter_text(key)

    element.send_keys.assert_called_once_with(expected)


def test_enter_text_element_presses_a_special_key_without_clearing():
    driver, element = _driver()

    driver.enter_text_element(element, SpecialKey.TAB)

    element.clear.assert_not_called()
    element.send_keys.assert_called_once_with(Keys.TAB)


def test_enter_text_element_clears_before_typing_text():
    driver, element = _driver()

    driver.enter_text_element(element, "hello")

    assert element.mock_calls[0] == ("clear", (), {})
    element.send_keys.assert_called_once_with("hello")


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

    element.clear.assert_called_once()
    element.send_keys.assert_called_once_with("hunter2")


def test_an_unsupported_special_key_is_refused():
    driver, _ = _driver()

    with pytest.raises(OpticsError) as excinfo:
        driver.enter_text(SpecialKey.PRINT_SCREEN)

    assert excinfo.value.code == Code.E0403


def test_an_unsupported_key_in_keyboard_entry_keeps_its_code():
    driver, _ = _driver()

    with pytest.raises(OpticsError) as excinfo:
        driver.enter_text_using_keyboard(SpecialKey.PRINT_SCREEN)

    assert excinfo.value.code == Code.E0403


def test_an_unsupported_key_does_not_clear_the_element():
    driver, element = _driver()

    with pytest.raises(OpticsError):
        driver.enter_text_element(element, SpecialKey.PRINT_SCREEN)

    element.clear.assert_not_called()
    element.send_keys.assert_not_called()
