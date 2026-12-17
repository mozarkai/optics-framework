import asyncio

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


def test_download_text_in_the_call_log_does_not_hide_a_navigation_error():
    class FailingPage:
        url = "about:blank"

        def is_closed(self):
            return False

        async def goto(self, *_args, **_kwargs):
            raise PlaywrightError(
                "Page.goto: net::ERR_CONNECTION_REFUSED\n"
                "Call log:\n"
                '  - navigating to "http://127.0.0.1/Download is starting"'
            )

    driver = Playwright({})
    driver.page = FailingPage()

    with pytest.raises(OpticsError, match="ERR_CONNECTION_REFUSED") as caught:
        driver.launch_app("http://127.0.0.1/Download is starting")

    assert caught.value.code == Code.E0102
    assert isinstance(caught.value.__cause__, PlaywrightError)


def test_download_launch_keeps_the_fallback_when_the_previous_tab_closes(monkeypatch):
    class Page:
        def __init__(self):
            self.closed = False
            self.fronted = False

        def is_closed(self):
            return self.closed

        async def bring_to_front(self):
            self.fronted = True

    previous = Page()
    fallback = Page()

    class NewPage(Page):
        async def close(self):
            self.closed = True
            previous.closed = True
            driver.page = fallback
            await fallback.bring_to_front()

    new_page = NewPage()

    class Context:
        async def new_page(self):
            return new_page

    async def direct_download(_url):
        return True

    driver = Playwright({})
    driver._context = Context()
    driver.page = previous
    monkeypatch.setattr(driver, "_navigate_to", direct_download)

    driver.launch_other_app("http://127.0.0.1/report.zip")

    assert driver.page is fallback
    assert fallback.fronted is True


def test_download_launch_selects_the_previous_page_before_closing_the_temporary_tab(monkeypatch):
    class Page:
        def __init__(self):
            self.fronted = False

        def is_closed(self):
            return False

        async def bring_to_front(self):
            self.fronted = True

    previous = Page()
    seen = []

    class NewPage(Page):
        async def close(self):
            seen.append(driver.page)

    class Context:
        async def new_page(self):
            return NewPage()

    async def direct_download(_url):
        return True

    driver = Playwright({})
    driver._context = Context()
    driver.page = previous
    monkeypatch.setattr(driver, "_navigate_to", direct_download)

    driver.launch_other_app("http://127.0.0.1/report.zip")

    assert seen == [previous]
    assert driver.page is previous
    assert previous.fronted is True


def test_download_launch_rechecks_tabs_after_close_handlers_interleave(monkeypatch):
    opener_started = asyncio.Event()
    finish_opener = asyncio.Event()

    class Page:
        def __init__(self):
            self.closed = False
            self.fronted = False

        def is_closed(self):
            return self.closed

        async def opener(self):
            opener_started.set()
            await finish_opener.wait()

        async def bring_to_front(self):
            if self.closed:
                raise AssertionError("Cannot bring a closed tab to the front")
            self.fronted = True

    previous = Page()
    fallback = Page()

    class NewPage(Page):
        async def close(self):
            previous.closed = True
            previous_handler = asyncio.create_task(driver._on_page_closed(previous))
            await opener_started.wait()
            self.closed = True
            await driver._on_page_closed(self)
            finish_opener.set()
            await previous_handler

    new_page = NewPage()

    class Context:
        def __init__(self):
            self.pages = [previous, fallback, new_page]

        async def new_page(self):
            return new_page

    async def direct_download(_url):
        return True

    driver = Playwright({})
    driver._context = Context()
    driver.page = previous
    monkeypatch.setattr(driver, "_navigate_to", direct_download)

    driver.launch_other_app("http://127.0.0.1/report.zip")

    assert driver.page is fallback
    assert fallback.fronted is True


def test_download_launch_waits_for_a_delayed_previous_tab_fallback(monkeypatch):
    handler_waiting = asyncio.Event()
    fallback_requested = asyncio.Event()
    opener_calls = 0

    class Page:
        def __init__(self):
            self.closed = False
            self.fronted = False

        def is_closed(self):
            return self.closed

        async def opener(self):
            nonlocal opener_calls
            opener_calls += 1
            if opener_calls == 1:
                handler_waiting.set()
                await fallback_requested.wait()
            else:
                fallback_requested.set()

        async def bring_to_front(self):
            if self.closed:
                raise AssertionError("Cannot bring a closed tab to the front")
            self.fronted = True

    previous = Page()
    fallback = Page()

    class NewPage(Page):
        async def close(self):
            previous.closed = True
            asyncio.create_task(driver._on_page_closed(previous))
            await handler_waiting.wait()
            self.closed = True

    new_page = NewPage()

    class Context:
        def __init__(self):
            self.pages = [previous, fallback, new_page]

        async def new_page(self):
            return new_page

    async def direct_download(_url):
        return True

    driver = Playwright({})
    driver._context = Context()
    driver.page = previous
    monkeypatch.setattr(driver, "_navigate_to", direct_download)

    driver.launch_other_app("http://127.0.0.1/report.zip")

    assert driver.page is fallback
    assert fallback.fronted is True
