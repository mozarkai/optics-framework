"""``AppiumWeb.count`` answers the locator check's match count for a hybrid web locator.

The count feeds ``locator_checks._count_one``, which turns any ``E02xx`` into 0 and anything else
into None. ``web_context`` reports a page it cannot attach to as ``E0201``, so a page that is merely
unread has to come back as None here: as a 0 it would join ``_source_counts``'s "every source counts
0" and skip the lookup for a locator that is perfectly good.

Everything runs against the in-process fake Appium server, with no device and no browser.
"""
import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.elementsources.appium_web import AppiumWeb
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

CHROME = "com.android.chrome"
# Three nodes carry id="checkout": the duplicate a match count is there to expose.
CART_PAGE = """<html><body>
  <button id="checkout">Place order</button>
  <div id="basket"><button id="checkout">Place order</button></div>
  <footer><button id="checkout">Place order</button></footer>
</body></html>"""
CHROME_CONTEXTS = [
    {"webviewName": f"WEBVIEW_{CHROME}", "info": {"Android-Package": CHROME},
     "pages": [{"url": "https://shop.test/cart"}]},
]
ONE_TAB = {"window_handles": ["tab-1"], "current_window_handle": "tab-1"}


def _chrome(monkeypatch, answers=None, page=CART_PAGE):
    """``AppiumWeb`` over a started Android session whose foreground app is Chrome, and the fake server behind it."""
    server = AppiumServer(answers={"mobile: getContexts": CHROME_CONTEXTS, **ONE_TAB, **(answers or {})}, page=page)
    driver = started_driver(
        monkeypatch, server,
        {"platformName": "Android", "automationName": "UiAutomator2", "appium:appPackage": CHROME},
    )
    return AppiumWeb(driver), server


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ("css=#checkout", 3),
        # The page reads fine and genuinely holds none, so 0 is the true count, not "cannot tell".
        ("css=#promo", 0),
        ("xpath=//*[@id='basket']", 1),
    ],
)
def test_count_reports_the_nodes_a_dom_locator_matches_in_the_page(monkeypatch, locator, expected):
    web, _ = _chrome(monkeypatch)

    assert web.count(locator) == expected


@pytest.mark.parametrize("locator", ["Place order", "android.widget.Button"])
def test_a_locator_this_source_cannot_read_is_unknown_and_never_enters_the_page(monkeypatch, locator):
    """Counting a text or native locator here would answer for a page that does not hold the element at all."""
    web, server = _chrome(monkeypatch)

    assert web.count(locator) is None
    assert server.commands("context") == []


def test_a_page_that_cannot_be_attached_to_counts_unknown_not_zero(monkeypatch):
    """An app with no automatable web content is E0201, which _count_one would otherwise read as a true 0."""
    web, _ = _chrome(monkeypatch, answers={"mobile: getContexts": []})

    assert web.count("css=#checkout") is None


def test_count_lets_a_dead_session_through(monkeypatch):
    """Swallowing the drop would report an ended session as a page this source cannot count."""
    dropped = InvalidSessionIdException("A session is either terminated or not started")
    web, _ = _chrome(monkeypatch, answers={"window_handles": dropped})

    with pytest.raises(OpticsError) as ended:
        web.count("css=#checkout")
    assert ended.value.code == Code.E0106
