"""Playwright launch, input, and tap diagnostics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, NotActed, OpticsError  # noqa: E402
from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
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


@pytest.mark.parametrize("method", ["launch_app", "launch_other_app"])
def test_navigation_timeout_keeps_an_open_browser_available(method):
    class SlowPage:
        url = "about:blank"

        def is_closed(self):
            return False

        async def goto(self, url, **kwargs):
            raise pw_driver.PlaywrightTimeoutError("Navigation timed out")

    driver = Playwright({})
    driver.page = SlowPage()
    driver._context = AsyncMock()
    driver._context.new_page.return_value = driver.page
    fallback = InstanceFallback([driver])
    launch = getattr(fallback, method)
    with pytest.raises(OpticsError) as caught:
        launch("https://example.invalid/")
    assert caught.value.code == Code.E0102
    assert isinstance(caught.value.__cause__, pw_driver.PlaywrightTimeoutError)
    assert fallback.active_instance is driver
    assert fallback.get_driver_session_id() is None


def test_browser_startup_timeout_without_a_page_disables_ordinary_calls(monkeypatch):
    driver = Playwright({})
    start = AsyncMock(side_effect=pw_driver.PlaywrightTimeoutError("Connection timed out"))
    monkeypatch.setattr(driver, "_start_browser", start)
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError) as caught:
        fallback.launch_app()
    assert caught.value.code == Code.E0102
    assert isinstance(caught.value.__cause__, pw_driver.PlaywrightTimeoutError)
    assert fallback.active_instance is None
    with pytest.raises(OpticsError):
        fallback.get_driver_session_id()
    start.assert_awaited_once()
