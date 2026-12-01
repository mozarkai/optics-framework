"""The clipboard in a Playwright session: which browsers have it, how a page that refuses it fails, and the clean-up."""
import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Page:
    """A page whose clipboard script answers with ``reply``; it keeps the clipboard writes it was asked for."""

    def __init__(self, url="https://shop.example/invite", reply=None):
        self.url = url
        self.reply = {} if reply is None else reply
        self.writes = []

    async def evaluate(self, script, arg=None):
        write, text = arg
        if write:
            self.writes.append(text)
        return self.reply


class Context:
    def __init__(self):
        self.grants = []

    async def grant_permissions(self, permissions, origin=None):
        self.grants.append((permissions, origin))


def session(browser="chromium", page=None):
    driver = Playwright({"capabilities": {"browser": browser}})
    driver.page = page or Page()
    driver._context = Context()
    return driver


@pytest.mark.parametrize(("browser", "supported"), [("chromium", True), ("webkit", True), ("firefox", False)])
def test_a_session_offers_the_clipboard_only_in_a_browser_that_has_it(browser, supported):
    driver = session(browser)

    assert driver.supports("get_clipboard_text") is supported
    assert driver.supports("set_clipboard_text") is supported


@pytest.mark.parametrize("use", [lambda d: d.get_clipboard_text(), lambda d: d.set_clipboard_text("x")], ids=["get", "set"])
def test_firefox_refuses_the_clipboard_with_e0105(use):
    driver = session("firefox")

    with pytest.raises(OpticsError) as refused:
        use(driver)

    assert refused.value.code == Code.E0105
    assert "firefox" in str(refused.value)


@pytest.mark.parametrize(("reply", "says"), [
    ({"error": "insecure"}, "secure page (https or localhost)"),
    ({"error": "NotAllowedError: Read permission denied."}, "Could not read the clipboard: NotAllowedError"),
], ids=["insecure page", "refused"])
def test_a_page_that_cannot_reach_the_clipboard_fails_with_e0401_and_says_why(reply, says):
    driver = session(page=Page(url="http://shop.example/invite", reply=reply))

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0401
    assert says in str(failed.value)


@pytest.mark.parametrize(("used", "cleared"), [(True, [""]), (False, [])], ids=["used", "untouched"])
def test_ending_a_session_empties_the_clipboard_only_when_it_used_it(used, cleared):
    page = Page(reply={"text": "REF-2026"})
    driver = session(page=page)
    if used:
        driver.get_clipboard_text()

    driver.terminate()

    assert page.writes == cleared
