"""Set Network in a Playwright session: the browser context goes offline and back, in every browser engine."""
import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Context:
    """A browser context that keeps each offline switch; ``refusal`` fails them."""

    def __init__(self, refusal=None):
        self.refusal = refusal
        self.offline = []

    async def set_offline(self, offline):
        if self.refusal:
            raise self.refusal
        self.offline.append(offline)


def session(browser, context=None):
    driver = Playwright({"capabilities": {"browser": browser, "action_timeout_ms": 400}})
    driver._context = context
    return driver


@pytest.mark.parametrize("browser", ["chromium", "firefox", "webkit"])
def test_every_browser_takes_its_context_offline_and_back(browser):
    context = Context()
    driver = session(browser, context)

    driver.set_network("offline")
    driver.set_network("online")

    assert context.offline == [True, False]
    assert driver.supports("set_network")


@pytest.mark.parametrize(("context", "code"), [
    (None, Code.E0102),
    (Context(PlaywrightError("Target page, context or browser has been closed")), Code.E0106),
    (Context(PlaywrightError("Protocol error (Network.emulateNetworkConditions): refused")), Code.E0401),
], ids=["before launch", "browser closed", "refused"])
def test_a_change_the_browser_cannot_make_fails_with_its_reason(context, code):
    driver = session("chromium", context)

    with pytest.raises(OpticsError) as failed:
        driver.set_network("offline")

    assert failed.value.code == code
