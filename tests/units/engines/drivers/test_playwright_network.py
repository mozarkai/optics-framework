"""Set Network error boundaries in a Playwright session (happy-path offline/online lives in test_playwright_journey.py)."""
import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Context:
    """A browser context whose ``set_offline`` raises ``refusal``."""

    def __init__(self, refusal):
        self.refusal = refusal

    async def set_offline(self, offline):
        raise self.refusal


def session(context=None):
    driver = Playwright({"capabilities": {"browser": "chromium", "action_timeout_ms": 400}})
    driver._context = context
    return driver


@pytest.mark.parametrize(("context", "code"), [
    (None, Code.E0102),
    (Context(PlaywrightError("Target page, context or browser has been closed")), Code.E0106),
    (Context(PlaywrightError("Protocol error (Network.emulateNetworkConditions): refused")), Code.E0401),
], ids=["before launch", "browser closed", "refused"])
def test_a_change_the_browser_cannot_make_fails_with_its_reason(context, code):
    driver = session(context)

    with pytest.raises(OpticsError) as failed:
        driver.set_network("offline")

    assert failed.value.code == code


class _FakeCdpSession:
    def __init__(self, calls, error=None):
        self.calls = calls
        self.error = error

    async def send(self, method, params=None):
        if self.error is not None:
            raise self.error
        self.calls.append((method, params))
        return {}


class _FakePage:
    def __init__(self):
        self.closed = False
        self.handlers = {}

    def is_closed(self):
        return self.closed

    def on(self, event, callback):
        self.handlers[event] = callback


class _FakeCdpContext:
    def __init__(self, page, error=None):
        self.pages = [page]
        self.cdp_calls = []
        self.error = error

    async def new_cdp_session(self, page):
        return _FakeCdpSession(self.cdp_calls, self.error)

    async def close(self):
        pass


def test_playwright_virtual_authenticator_enables_webauthn_once_per_page_and_resets():
    import asyncio
    from optics_framework.engines.drivers.cdp_responses import PASSKEY_OPTIONS

    page = _FakePage()
    context = _FakeCdpContext(page)
    driver = session(context)
    driver.page = page

    assert driver.supports("use_virtual_authenticator") is True
    driver.use_virtual_authenticator()
    driver.use_virtual_authenticator()

    assert context.cdp_calls == [
        ("WebAuthn.enable", None),
        ("WebAuthn.addVirtualAuthenticator", {"options": PASSKEY_OPTIONS}),
    ]
    # A page opened after Use Virtual Authenticator also receives the CDP setup via _on_page_opened.
    popup = _FakePage()
    context.pages.append(popup)

    async def open_popup():
        driver._on_page_opened(popup)
        await asyncio.sleep(0)

    driver.run(open_popup())
    assert len(context.cdp_calls) == 4

    driver.terminate()
    assert driver._virtual_auth_enabled is False


@pytest.mark.parametrize(("browser", "setup", "code"), [
    ("firefox", lambda d: None, Code.E0105),
    ("webkit", lambda d: None, Code.E0105),
    ("chromium", lambda d: None, Code.E0102),
    ("chromium", lambda d: setattr(d, "_context", _FakeCdpContext(d.page, PlaywrightError("Target page, context or browser has been closed"))), Code.E0106),
    ("chromium", lambda d: setattr(d, "_context", _FakeCdpContext(d.page, PlaywrightError("Protocol error (WebAuthn.enable): refused"))), Code.E0105),
], ids=["firefox", "webkit", "before launch", "browser closed", "cdp refused"])
def test_playwright_virtual_authenticator_refuses_non_chromium_and_cdp_errors(browser, setup, code):
    page = _FakePage()
    driver = Playwright({"capabilities": {"browser": browser, "action_timeout_ms": 400}})
    driver.page = page
    setup(driver)

    with pytest.raises(OpticsError) as failed:
        driver.use_virtual_authenticator()

    assert failed.value.code == code
