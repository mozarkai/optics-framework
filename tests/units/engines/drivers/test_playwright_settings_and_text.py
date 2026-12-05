"""Playwright launch, input, and tap diagnostics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.utils import SpecialKey  # noqa: E402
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


class InterruptedTouches:
    """A CDP session that records each touch, where a moving finger is interrupted."""

    def __init__(self, log):
        self.log = log

    async def send(self, method, params):
        self.log.append((params["type"], *(value for point in params["touchPoints"] for value in (point["x"], point["y"]))))
        if params["type"] == "touchMove":
            raise pw_driver.PlaywrightError("The drag was interrupted")

    async def detach(self):
        pass


class InterruptedPage:
    """A page whose mouse and touch screen record each move, press and release, and where a gesture is interrupted
    midway: the hold of a long press and the dragging move each raise."""

    def __init__(self):
        self.log = []
        self.mouse = self
        self.context = self

    async def new_cdp_session(self, page):
        return InterruptedTouches(self.log)

    async def evaluate(self, script):
        return 1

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


def test_a_missing_storage_state_file_fails_the_launch_and_closes_the_browser(process, tmp_path):
    driver = Playwright({"capabilities": {"browser": "firefox", "storage_state": str(tmp_path / "missing.json")}})
    with pytest.raises(OpticsError) as caught:
        driver.launch_app()
    assert caught.value.code == Code.E0501
    assert process.log == ["start", "launch firefox", "close", "stop"]


def test_storage_state_is_refused_with_the_browsers_own_context(process):
    driver = Playwright({"url": "http://127.0.0.1:9222",
                         "capabilities": {"context": "existing", "storage_state": "auth.json"}})
    with pytest.raises(OpticsError) as caught:
        driver.launch_app()
    assert caught.value.code == Code.E0501
    assert process.log == []


def test_special_keys_are_pressed_not_typed():
    driver = on_page()
    driver.enter_text_using_keyboard(SpecialKey.ENTER)
    assert driver.page.log == [("press", "Enter")]


def test_secret_prefix_is_not_typed():
    driver = on_page()
    driver.enter_text_element("#password", "@:secret")
    assert driver.page.log == [("fill", "#password", "secret")]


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
    with pytest.raises(pw_driver.PlaywrightTimeoutError, match="Waiting for the target button to reappear") as error:
        driver.press_element(locator)
    summary, call_log = str(error.value).splitlines()
    assert summary == "Waiting for the target button to reappear (Last observed state: The element is disabled.)"
    assert call_log == "Locator call log"


@pytest.mark.parametrize(("touch", "gesture", "pressed"), [
    pytest.param(False, lambda driver: driver.long_press((10, 20), 1), [("move", 10, 20), "down", "up"],
                 id="a long press"),
    pytest.param(False, lambda driver: driver.drag((10, 20), (30, 40)),
                 [("move", 10, 20), "down", ("move", 30, 40), "up"], id="a drag"),
    pytest.param(True, lambda driver: driver.long_press((10, 20), 1), [("touchStart", 10, 20), ("touchEnd",)],
                 id="a touch hold"),
    pytest.param(True, lambda driver: driver.drag((10, 20), (30, 40)),
                 [("touchStart", 10, 20), ("touchMove", 12, 22), ("touchEnd",)], id="a touch drag"),
])
def test_an_interrupted_gesture_still_releases_the_button_or_finger(touch, gesture, pressed):
    driver = Playwright({})
    driver._touch = touch
    driver.page = InterruptedPage()
    with pytest.raises(pw_driver.PlaywrightError, match="interrupted"):
        gesture(driver)
    assert driver.page.log == pressed
