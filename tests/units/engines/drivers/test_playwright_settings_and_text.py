"""Playwright launch, input, and tap diagnostics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import NotActed  # noqa: E402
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



def test_zoomed_webkit_refuses_iframe_tap_when_ancestor_overlay_covers_it():
    async def exercise():
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(headless=True)
            except Exception as error:
                pytest.skip(f"Chromium is not installed for Playwright: {error}")
            try:
                page = await browser.new_page(viewport={"width": 800, "height": 600})
                await page.set_content("""
                    <iframe id="child"
                        srcdoc="<html><body style='margin:0'><button id='target' style='width:160px;height:80px'>Tap</button></body></html>"
                        style="position:absolute;left:100px;top:100px;width:300px;height:200px;border:0">
                    </iframe>
                    <div id="overlay" style="position:absolute;left:100px;top:100px;width:300px;height:200px;z-index:10;background:rgba(0,0,0,.1)"></div>
                """)
                driver = Playwright({"action_timeout_ms": 100, "capabilities": {"browser": "webkit"}})
                driver.page = page
                driver._touch = True
                driver._press_at = AsyncMock()

                target = page.frame_locator("#child").locator("#target")
                with pytest.raises(pw_driver.PlaywrightTimeoutError, match="overlay in an ancestor frame"):
                    await driver._tap_on_zoomed_webkit(target, 100)

                driver._press_at.assert_not_awaited()
            finally:
                await browser.close()

    asyncio.run(exercise())
