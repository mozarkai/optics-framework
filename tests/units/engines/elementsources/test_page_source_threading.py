"""A page-source lookup checks the screen its own read fetched, even when another thread reads in between.

`optics serve`'s workspace stream reads the page source on a worker thread without
`keyword_lock`, so its read can land between a keyword's read and that keyword's checks.
Each test forces that order: right after the step's read, a second thread reads another screen.
"""
import threading

import pytest

from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource

ANDROID_LOGIN = (
    '<hierarchy rotation="0">'
    '<android.widget.TextView text="Login" bounds="[10,10][100,50]"/>'
    "</hierarchy>"
)
ANDROID_SETTINGS = (
    '<hierarchy rotation="0">'
    '<android.widget.TextView text="Settings" bounds="[20,20][200,80]"/>'
    "</hierarchy>"
)


def _screens(*pages):
    """Serve ``pages`` in the order they are read."""
    queue = list(pages)
    return lambda: queue.pop(0)


def _another_thread_reads_after_each_read(source):
    """Make every read on the calling thread followed, before it returns, by a read on another thread."""
    read = source.get_page_source
    step_thread = threading.get_ident()
    errors: list[BaseException] = []

    def other_read():
        try:
            read()
        except BaseException as exc:  # surfaced by the caller
            errors.append(exc)

    def step_read(*args, **kwargs):
        result = read(*args, **kwargs)
        if threading.get_ident() == step_thread:
            reader = threading.Thread(target=other_read)
            reader.start()
            reader.join(timeout=5)
            assert not reader.is_alive(), "the other thread's read did not finish"
        return result

    source.get_page_source = step_read
    return errors


class _AppiumDriver:
    """The Optics Appium wrapper as `AppiumPageSource` uses it: a raw `driver` and `page_source()`."""

    def __init__(self, page_source):
        self.driver = object()
        self.page_source = page_source


def test_appium_presence_check_uses_its_own_read_when_another_thread_reads():
    source = AppiumPageSource(driver=_AppiumDriver(_screens(ANDROID_LOGIN, ANDROID_SETTINGS)))
    errors = _another_thread_reads_after_each_read(source)

    found = source.check_elements(["Login", "Settings"])

    assert not errors
    # The step read the Login screen: Settings is only on the screen the other thread read.
    assert found == [True, False]


def test_playwright_listing_uses_its_own_read_when_another_thread_reads():
    pytest.importorskip("playwright")
    from optics_framework.engines.drivers.playwright import Playwright
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    serve = _screens(
        '<html><body><button id="login">Login</button></body></html>',
        '<html><body><button id="settings">Settings</button></body></html>',
    )

    class Page:
        async def content(self):
            return serve()

        async def evaluate(self, script, xpaths):
            return [{"x": 0, "y": 0, "width": 20, "height": 20} for _ in xpaths]

    driver = Playwright({"capabilities": {"settle_timeout_ms": 0}})
    driver.page = Page()
    source = PlaywrightPageSource(driver=driver)
    errors = _another_thread_reads_after_each_read(source)

    texts = [element["text"] for element in source.get_interactive_elements(["buttons"])]

    assert not errors
    assert texts == ["Login"]
