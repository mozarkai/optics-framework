"""Playwright launch, input, and tap diagnostics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import NotActed  # noqa: E402
from optics_framework.engines.drivers import playwright as pw_driver  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


class PlaywrightProcess:
    """The Playwright process: it starts and stops, and launches a browser of any type that closes when asked."""

    def __init__(self):
        self.log = []

    async def start(self):
        self.log.append("start")
        return self

    async def stop(self):
        self.log.append("stop")

    def __getattr__(self, browser_type):
        process = self

        class Browser:
            async def close(self):
                process.log.append("close")

        class BrowserType:
            async def launch(self, **options):
                process.log.append(f"launch {browser_type}")
                return Browser()

        return BrowserType()


class Page:
    """A page whose keyboard and fields record what reaches them; every locator is a text field."""

    def __init__(self):
        self.log = []
        self.keyboard = self

    async def press(self, key):
        self.log.append(("press", key))

    async def type(self, text):
        self.log.append(("type", text))

    def locator(self, selector):
        page = self

        class Field:
            async def evaluate(self, script, arg=None):
                return True

            async def fill(self, text):
                page.log.append(("fill", selector, text))

        return Field()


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


@pytest.fixture
def process(monkeypatch):
    process = PlaywrightProcess()
    monkeypatch.setattr(pw_driver, "async_playwright", lambda: process)
    return process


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


class TouchPage:
    """A phone page 400 x 800 whose CDP session records each touch, and where the fingers' first move is interrupted."""

    viewport_size = {"width": 400, "height": 800}

    def __init__(self):
        self.touches, self.detached = [], False
        self.context = self

    async def new_cdp_session(self, page):
        return self

    async def send(self, method, params):
        self.touches.append((params["type"], [(p["x"], p["y"]) for p in params["touchPoints"]]))
        if params["type"] == "touchMove":
            raise pw_driver.PlaywrightError("The pinch was interrupted")

    async def detach(self):
        self.detached = True

    async def wait_for_timeout(self, timeout):
        pass

    def is_closed(self):
        return False


def test_an_interrupted_pinch_still_lifts_both_fingers():
    driver = Playwright({"capabilities": {"device": "Pixel 7"}})
    driver._context, driver._touch, driver.page = object(), True, TouchPage()
    with pytest.raises(pw_driver.PlaywrightError, match="interrupted"):
        driver.pinch((200, 400), "in", 50)
    # The point has 200 px of room to each side, so the square is 400 wide and the reach 199.5: a tenth of it apart.
    kinds, fingers = zip(*driver.page.touches)
    assert kinds == ("touchStart", "touchMove", "touchEnd")
    # The first move is a tenth of the way from a tenth to half the reach, and the end lifts every finger.
    assert [[x for x, _ in step] for step in fingers] == [
        pytest.approx([200 - 19.95, 200 + 19.95]), pytest.approx([200 - 27.93, 200 + 27.93]), []]
    assert driver.page.detached


def test_a_pinch_on_a_page_without_touch_is_refused_before_it_touches():
    driver = Playwright({"capabilities": {}})
    driver._context, driver._touch, driver.page = object(), False, TouchPage()
    with pytest.raises(pw_driver.OpticsError) as refused:
        driver.pinch((200, 400), "in", 50)
    assert (refused.value.code.name, driver.page.touches) == ("E0105", [])
