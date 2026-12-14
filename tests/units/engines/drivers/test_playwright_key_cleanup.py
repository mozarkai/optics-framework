import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from playwright.async_api import Error as PlaywrightError

from optics_framework.common.error import OpticsError
from optics_framework.engines.drivers.playwright import Playwright


def make_driver(keyboard):
    driver = Playwright.__new__(Playwright)
    driver.page = SimpleNamespace(keyboard=keyboard)
    return driver


def test_failed_chord_releases_modifiers_in_reverse_order():
    keyboard = SimpleNamespace(
        press=AsyncMock(side_effect=PlaywrightError("Unknown key: DefinitelyNotAKey")),
        up=AsyncMock(),
    )
    with pytest.raises(OpticsError):
        asyncio.run(make_driver(keyboard)._press_key("Control+Shift+DefinitelyNotAKey"))
    assert keyboard.up.await_args_list == [call("Shift"), call("Control")]


def test_successful_native_chord_is_passed_through():
    keyboard = SimpleNamespace(press=AsyncMock(), up=AsyncMock())
    asyncio.run(make_driver(keyboard)._press_key("ControlOrMeta+a"))
    keyboard.press.assert_awaited_once_with("ControlOrMeta+a")
    keyboard.up.assert_not_awaited()


def test_cleanup_error_does_not_hide_original_error():
    keyboard = SimpleNamespace(
        press=AsyncMock(side_effect=PlaywrightError("Unknown key: DefinitelyNotAKey")),
        up=AsyncMock(side_effect=PlaywrightError("Keyboard closed")),
    )
    with pytest.raises(OpticsError):
        asyncio.run(make_driver(keyboard)._press_key("Control+DefinitelyNotAKey"))
    keyboard.up.assert_awaited_once_with("Control")
