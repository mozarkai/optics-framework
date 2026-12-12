"""The clipboard in a Playwright session: which browsers have it, how a page that refuses it fails, and the clean-up."""
import asyncio

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from urllib.parse import urlsplit  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Page:
    """A page whose clipboard script answers with ``reply``; ``clipboard`` keeps the writes every page made."""

    def __init__(self, clipboard, url="https://shop.example/invite", reply=None, hang=False, refuse=False, context=None):
        self.clipboard = clipboard
        self.context = context
        self.url = url
        self.reply = {} if reply is None else reply
        self.hang = hang
        self.refuse = refuse
        self.closed = False

    def is_closed(self):
        return self.closed

    async def route(self, url, handler):
        pass

    async def goto(self, url):
        self.url = url

    async def evaluate(self, script, arg=None):
        if self.hang:
            await asyncio.Event().wait()
        write, text = arg
        if write and (self.refuse or (self.context and not self.context.may_write(self.url))):
            return {"error": "NotAllowedError: Write permission denied."}
        if write and self.url.startswith("https://"):
            self.clipboard.append(text)
            return {}
        return self.reply if not write else {"error": "insecure"}

    async def close(self):
        pass


class Context:
    """Chromium writes only where ``clipboard-write`` was granted; WebKit writes without a grant and knows no such name."""

    def __init__(self, clipboard, grant_error=None, hang=False, refuse=False, browser="chromium"):
        self.clipboard = clipboard
        self.grant_error = grant_error
        self.hang = hang
        self.refuse = refuse
        self.browser = browser
        self.grants = []

    async def grant_permissions(self, permissions, origin=None):
        if self.grant_error:
            raise self.grant_error
        if self.browser == "webkit" and "clipboard-write" in permissions:
            raise PlaywrightError("Unknown permission: clipboard-write")
        self.grants.append((list(permissions), origin))

    def may_write(self, url):
        if self.browser == "webkit":
            return True
        parts = urlsplit(url)
        return any("clipboard-write" in names and origin in (None, f"{parts.scheme}://{parts.netloc}") for names, origin in self.grants)

    async def new_page(self):
        return Page(self.clipboard, url="about:blank", hang=self.hang, refuse=self.refuse, context=self)


class Browser:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


def session(browser="chromium", url="https://shop.example/invite", reply=None, grant_error=None, hang=False, refuse=False):
    driver = Playwright({"capabilities": {"browser": browser, "action_timeout_ms": 400}})
    clipboard = []
    driver.page = Page(clipboard, url=url, reply=reply)
    driver._context = Context(clipboard, grant_error, hang, refuse, browser)
    driver._browser = Browser()
    return driver, clipboard


@pytest.mark.parametrize(("browser", "supported"), [("chromium", True), ("firefox", False)])
def test_a_session_offers_the_clipboard_only_in_a_browser_that_has_it(browser, supported):
    driver, _ = session(browser)

    assert driver.supports("get_clipboard_text") is supported
    assert driver.supports("set_clipboard_text") is supported


def test_firefox_refuses_the_clipboard_with_e0105():
    driver, _ = session("firefox")

    with pytest.raises(OpticsError) as refused:
        driver.get_clipboard_text()

    assert refused.value.code == Code.E0105
    assert "firefox" in str(refused.value)


@pytest.mark.parametrize(("url", "reply", "grant_error", "says"), [
    ("https://shop.example/invite", {"error": "NotAllowedError: Read permission denied."}, None,
     "Could not read the clipboard: NotAllowedError"),
    ("https://shop.example/invite", None, PlaywrightError("Unknown permission: clipboard-read"),
     "Could not read the clipboard: Unknown permission"),
], ids=["refused", "grant failed"])
def test_a_page_that_cannot_reach_the_clipboard_fails_with_e0401_and_says_why(url, reply, grant_error, says):
    driver, _ = session(url=url, reply=reply, grant_error=grant_error)

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0401
    assert says in str(failed.value)


def test_a_closed_page_surfaces_as_e0106_from_clipboard():
    driver, _ = session(grant_error=PlaywrightError("Target page, context or browser has been closed"))

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0106


def test_about_blank_does_not_grant_context_wide_or_mark_clipboard_used():
    driver, clipboard = session(url="about:blank", reply={"error": "insecure"})

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0401
    assert driver._context.grants == []
    assert driver._clipboard_used is False

    driver.terminate()

    assert clipboard == []


@pytest.mark.parametrize(("browser", "used", "last_url", "refuse", "cleared"), [
    ("chromium", True, "http://plain.example/", False, [""]),
    ("webkit", True, "https://shop.example/invite", False, [""]),
    ("chromium", False, "https://shop.example/invite", False, []),
    ("chromium", True, "https://shop.example/invite", True, []),
], ids=["used, then an insecure page", "webkit", "untouched", "clear refused"])
def test_ending_a_session_empties_the_clipboard_only_when_it_used_it(internal_log, browser, used, last_url, refuse, cleared):
    driver, clipboard = session(browser, reply={"text": "REF-2026"}, refuse=refuse)
    if used:
        driver.get_clipboard_text()
    driver.page.url = last_url

    driver.terminate()

    said = [text for _, text in internal_log]
    assert clipboard == cleared
    assert any("may still hold" in text for text in said) is refuse


def test_launching_again_after_the_last_tab_closed_empties_the_clipboard_first(monkeypatch):
    driver, clipboard = session(reply={"text": "REF-2026"})
    browser = driver._browser
    driver.get_clipboard_text()
    driver.page.closed = True

    async def start_browser():
        driver.page, driver._context, driver._browser = Page([]), Context([]), Browser()

    monkeypatch.setattr(driver, "_start_browser", start_browser)

    driver.launch_app(None)

    assert clipboard == [""]
    assert browser.closed is True


def _lost_browser(monkeypatch, url):
    driver, _ = session()
    driver.config = {"url": url} if url else {}
    driver.page.closed = True

    async def start_browser():
        raise OpticsError(Code.E0102, "connect ECONNREFUSED 127.0.0.1:9222")

    monkeypatch.setattr(driver, "_start_browser", start_browser)
    return driver


def test_launching_again_in_a_remote_browser_that_is_gone_ends_the_session(monkeypatch):
    driver = _lost_browser(monkeypatch, "http://127.0.0.1:9222")

    with pytest.raises(OpticsError) as raised:
        driver.launch_app("https://shop.example")

    assert raised.value.code == Code.E0106


def test_launching_again_where_the_browser_cannot_start_stays_a_launch_failure(monkeypatch):
    driver = _lost_browser(monkeypatch, None)

    with pytest.raises(OpticsError) as raised:
        driver.launch_app("https://shop.example")

    assert raised.value.code == Code.E0102


def test_a_clipboard_clean_up_that_hangs_still_closes_the_browser():
    driver, _ = session(reply={"text": "REF-2026"}, hang=True)
    browser = driver._browser
    driver.get_clipboard_text()

    driver.terminate()

    assert browser.closed is True


@pytest.mark.parametrize(("config", "host"), [
    ({"capabilities": {"headless": True}}, False),
    ({"capabilities": {}}, True),
    ({"capabilities": {"headless": True, "app": "app.js"}}, True),
    ({"url": "ws://browser.example:3000", "capabilities": {"headless": True}}, True),
], ids=["headless", "headed", "electron", "remote browser claimed headless"])
def test_only_a_headless_browser_it_launches_keeps_its_own_clipboard(config, host):
    assert Playwright(config).uses_host_clipboard() is host


@pytest.mark.parametrize(("config", "grants"), [
    ({"capabilities": {"headless": True}}, True),
    ({"capabilities": {}}, False),
    ({"capabilities": {"browser": "webkit", "headless": True}}, False),
], ids=["headless chromium", "headed", "headless webkit"])
def test_startup_clipboard_write_grant_only_for_headless_chromium_optics_launches(config, grants):
    driver = Playwright(config)
    context = Context([])
    driver._context = context

    asyncio.run(driver._allow_page_copies())

    assert ([(["clipboard-write"], None)] if grants else []) == context.grants
