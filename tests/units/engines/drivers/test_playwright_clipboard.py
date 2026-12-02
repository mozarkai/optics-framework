"""The clipboard in a Playwright session: which browsers have it, how a page that refuses it fails, and the clean-up."""
import asyncio

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Page:
    """A page whose clipboard script answers with ``reply``; ``clipboard`` keeps the writes every page made."""

    def __init__(self, clipboard, url="https://shop.example/invite", reply=None, hang=False, refuse=False):
        self.clipboard = clipboard
        self.url = url
        self.reply = {} if reply is None else reply
        self.hang = hang
        self.refuse = refuse

    async def route(self, url, handler):
        pass

    async def goto(self, url):
        self.url = url

    async def evaluate(self, script, arg=None):
        if self.hang:
            await asyncio.Event().wait()
        write, text = arg
        if write and self.refuse:
            return {"error": "NotAllowedError: Write permission denied."}
        if write and self.url.startswith("https://"):
            self.clipboard.append(text)
            return {}
        return self.reply if not write else {"error": "insecure"}

    async def close(self):
        pass


class Context:
    def __init__(self, clipboard, grant_error=None, hang=False, refuse=False):
        self.clipboard = clipboard
        self.grant_error = grant_error
        self.hang = hang
        self.refuse = refuse
        self.grants = []

    async def grant_permissions(self, permissions, origin=None):
        if self.grant_error:
            raise self.grant_error
        self.grants.append((list(permissions), origin))

    async def new_page(self):
        return Page(self.clipboard, url="about:blank", hang=self.hang, refuse=self.refuse)


class Browser:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


def session(browser="chromium", url="https://shop.example/invite", reply=None, grant_error=None, hang=False, refuse=False):
    driver = Playwright({"capabilities": {"browser": browser, "action_timeout_ms": 400}})
    clipboard = []
    driver.page = Page(clipboard, url=url, reply=reply)
    driver._context = Context(clipboard, grant_error, hang, refuse)
    driver._browser = Browser()
    return driver, clipboard


@pytest.mark.parametrize(("browser", "supported"), [("chromium", True), ("webkit", True), ("firefox", False)])
def test_a_session_offers_the_clipboard_only_in_a_browser_that_has_it(browser, supported):
    driver, _ = session(browser)

    assert driver.supports("get_clipboard_text") is supported
    assert driver.supports("set_clipboard_text") is supported


@pytest.mark.parametrize("use", [lambda d: d.get_clipboard_text(), lambda d: d.set_clipboard_text("x")], ids=["get", "set"])
def test_firefox_refuses_the_clipboard_with_e0105(use):
    driver, _ = session("firefox")

    with pytest.raises(OpticsError) as refused:
        use(driver)

    assert refused.value.code == Code.E0105
    assert "firefox" in str(refused.value)


@pytest.mark.parametrize(("url", "reply", "grant_error", "says"), [
    ("http://shop.example/invite", {"error": "insecure"}, None, "secure page (https or localhost)"),
    ("https://shop.example/invite", {"error": "NotAllowedError: Read permission denied."}, None,
     "Could not read the clipboard: NotAllowedError"),
    ("https://shop.example/invite", None, PlaywrightError("Unknown permission: clipboard-read"),
     "Could not read the clipboard: Unknown permission"),
], ids=["insecure page", "refused", "grant failed"])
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


@pytest.mark.parametrize(("used", "last_url", "refuse", "cleared"), [
    (True, "https://shop.example/invite", False, [""]),
    (True, "http://plain.example/", False, [""]),
    (False, "https://shop.example/invite", False, []),
    (True, "https://shop.example/invite", True, []),
], ids=["used", "used, then an insecure page", "untouched", "clear refused"])
def test_ending_a_session_empties_the_clipboard_only_when_it_used_it(internal_log, used, last_url, refuse, cleared):
    driver, clipboard = session(reply={"text": "REF-2026"}, refuse=refuse)
    if used:
        driver.get_clipboard_text()
    driver.page.url = last_url

    driver.terminate()

    said = [text for _, text in internal_log]
    assert clipboard == cleared
    assert any("may still hold" in text for text in said) is refuse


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
