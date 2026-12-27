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
