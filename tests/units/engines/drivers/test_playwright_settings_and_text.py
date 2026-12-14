"""Playwright launch, input, and tap diagnostics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, NotActed, OpticsError  # noqa: E402
from optics_framework.common.session_liveness import is_dead_session_error  # noqa: E402
from optics_framework.engines.drivers import playwright as pw_driver  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


class Page:
    """Minimal page stub for popup DOM evaluation tests."""


class InterruptedPage:
    """A page whose mouse records each move, press and release, and where a gesture is interrupted midway: the hold
    of a long press and the dragging move each raise."""

    def __init__(self):
        self.log = []
        self.mouse = self

    async def move(self, x, y, steps=1):
        self.log.append(("move", x, y))
        if steps > 1:
            raise pw_driver.PlaywrightError("The drag was interrupted")

    async def down(self):
        self.log.append("down")

    async def up(self):
        self.log.append("up")

    async def wait_for_timeout(self, timeout):
        raise pw_driver.PlaywrightError("The hold was interrupted")

    def is_closed(self):
        return False


def on_page():
    driver = Playwright({})
    driver.page = Page()
    return driver


def test_a_popup_dom_timeout_leaves_the_screen_unreadable():
    class SlowPage:
        async def evaluate(self, script, arg):
            await asyncio.Event().wait()

    driver = Playwright({"action_timeout_ms": 5})
    driver.page = SlowPage()

    assert not driver.popup_screen("<html><body></body></html>").readable


def test_a_closed_browser_surfaces_the_popup_dom_error():
    driver = on_page()
    driver.page.evaluate = AsyncMock(side_effect=pw_driver.PlaywrightError("Target closed"))

    with pytest.raises(pw_driver.PlaywrightError, match="Target closed"):
        driver.popup_screen("<html><body></body></html>")


def test_zoomed_webkit_reports_the_timeout_when_a_disabled_target_disappears():
    driver = Playwright({"capabilities": {"browser": "webkit"}})
    driver._touch = True
    driver.page = Page()
    driver.page.evaluate = AsyncMock(return_value=0.4)

    class Locator:
        disappeared = False

        async def scroll_into_view_if_needed(self, *, timeout):
            if self.disappeared:
                raise pw_driver.PlaywrightTimeoutError("Waiting for the target button to reappear\nLocator call log")

        async def is_enabled(self, *, timeout):
            self.disappeared = True
            return False

    locator = Locator()
    with pytest.raises(NotActed) as error:
        driver.press_element(locator)
    assert error.value.summary.endswith(
        "Waiting for the target button to reappear (Last observed state: The element is disabled.)")
    assert str(error.value.__cause__).splitlines()[1] == "Locator call log"


class _Browser:
    def __init__(self, connected):
        self._connected = connected

    def is_connected(self):
        return self._connected


class _ClosedPage:
    def is_closed(self):
        return True


class _OpenPage:
    def is_closed(self):
        return False

    async def goto(self, url, timeout=None, wait_until=None):
        raise pw_driver.PlaywrightError("Target closed")


@pytest.mark.parametrize(("browser", "page", "url", "code", "dead"), [
    pytest.param(None, None, None, Code.E0102, False, id="a first start that is refused"),
    pytest.param(_Browser(False), _ClosedPage(), None, Code.E0106, True, id="a reconnect that is refused"),
    pytest.param(_Browser(True), _OpenPage(), "https://shop.example/", Code.E0106, True,
                 id="a page that closes during launch"),
])
def test_launch_reports_a_gone_browser_as_the_session_ending(browser, page, url, code, dead):
    driver = Playwright({})
    driver._browser = browser
    driver.page = page
    refused = OpticsError(Code.E0102, "BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:58384")
    driver._start_browser = AsyncMock(side_effect=refused)
    driver._end_session = AsyncMock()
    driver._cleanup_resources = AsyncMock()

    with pytest.raises(OpticsError) as caught:
        driver.launch_app(url)

    assert (caught.value.code, is_dead_session_error(caught.value)) == (code, dead)
    assert "ECONNREFUSED" in caught.value.summary or "Target closed" in caught.value.summary


@pytest.mark.parametrize(("gesture", "pressed"), [
    pytest.param(lambda driver: driver.long_press((10, 20), 1), [("move", 10, 20), "down", "up"], id="a long press"),
    pytest.param(lambda driver: driver.drag((10, 20), (30, 40)), [("move", 10, 20), "down", ("move", 30, 40), "up"],
                 id="a drag"),
])
def test_an_interrupted_gesture_still_releases_the_mouse_button(gesture, pressed):
    driver = Playwright({})
    driver.page = InterruptedPage()
    with pytest.raises(pw_driver.PlaywrightError, match="interrupted"):
        gesture(driver)
    assert driver.page.log == pressed
