"""Playwright launch, input, and tap diagnostics."""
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


@pytest.fixture
def process(monkeypatch):
    process = PlaywrightProcess()
    monkeypatch.setattr(pw_driver, "async_playwright", lambda: process)
    return process


def on_page():
    driver = Playwright({})
    driver.page = Page()
    return driver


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


def test_zoomed_webkit_taps_offset_iframe_target():
    driver = Playwright({"capabilities": {"browser": "webkit"}})
    driver._touch = True
    driver.page = Page()
    driver.page.touchscreen = type("Touch", (), {"tap": AsyncMock()})()

    async def fake_eval(script, arg=None):
        if arg is None:
            return 0.5
        x, y = arg
        return [x * 0.5, y * 0.5]

    driver.page.evaluate = fake_eval

    class FrameLocator:
        async def scroll_into_view_if_needed(self, *, timeout):
            return None

        async def is_enabled(self, *, timeout):
            return True

        async def evaluate(self, script, *, timeout):
            return {"framePoint": [0.25, 0.5]}

        async def bounding_box(self, *, timeout):
            return {"x": 300.0, "y": 250.0, "width": 200.0, "height": 40.0}

    driver.press_element(FrameLocator())
    driver.page.touchscreen.tap.assert_awaited_once_with(175.0, 135.0)


def test_zoomed_webkit_taps_exposed_point_when_center_is_covered():
    driver = Playwright({"capabilities": {"browser": "webkit"}})
    driver._touch = True
    driver.page = Page()
    driver.page.touchscreen = type("Touch", (), {"tap": AsyncMock()})()
    driver.page.evaluate = AsyncMock(return_value=0.4)

    class CoveredCenterLocator:
        calls = 0

        async def scroll_into_view_if_needed(self, *, timeout):
            return None

        async def is_enabled(self, *, timeout):
            return True

        async def evaluate(self, script, *, timeout):
            self.calls += 1
            if self.calls == 1:
                return {"reason": "No tested point can receive a tap. Check for an overlay or pointer-events styling."}
            return {"point": [42.0, 84.0]}

    driver.press_element(CoveredCenterLocator())
    driver.page.touchscreen.tap.assert_awaited_once_with(42.0, 84.0)
