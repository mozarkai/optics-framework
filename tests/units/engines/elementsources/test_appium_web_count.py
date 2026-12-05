"""``AppiumWeb.count`` answers the locator check's match count for a hybrid web locator.

The count feeds ``locator_checks._count_one``, which turns any ``E02xx`` into 0 and anything else
into None. ``web_context`` reports a page it cannot attach to as ``E0201``, so a page that is merely
unread has to come back as None here: as a 0 it would join ``_source_counts``'s "every source counts
0" and skip the lookup for a locator that is perfectly good.
"""
from contextlib import contextmanager

import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.elementsources.appium_web import AppiumWeb

CSS = "css=.btn"
DOM_XPATH = "//div[@id='cart']"


class _Page:
    """The web context's driver: answers find_elements with a fixed match list, or raises."""

    def __init__(self, matches=(), raises=None):
        self._matches = list(matches)
        self._raises = raises

    def find_elements(self, by, value):
        if self._raises is not None:
            raise self._raises
        return list(self._matches)


class _Driver:
    def __init__(self, page, platform="android", entering=None):
        self.page = page
        self._platform = platform
        self._entering = entering
        self.entered = 0

    def native_ui_platform(self):
        return self._platform

    @contextmanager
    def web_context(self, queries):
        self.entered += 1
        if self._entering is not None:
            raise self._entering
        yield self.page


def _source(matches=(), raises=None, platform="android", entering=None):
    driver = _Driver(_Page(matches, raises), platform, entering)
    return AppiumWeb(driver), driver


@pytest.mark.parametrize(
    ("locator", "matches", "platform", "expected", "enters_page"),
    [
        # Three nodes carry the locator, so the check is told three.
        (CSS, ("a", "b", "c"), "android", 3, True),
        (CSS, ("a",), "android", 1, True),
        # The page reads fine and genuinely holds none: find_elements answers [], so 0 is the true count.
        (CSS, (), "android", 0, True),
        (DOM_XPATH, ("a", "b"), "ios", 2, True),
        # Not a DOM locator, so this source cannot tell and must not enter the page.
        ("text=Submit", ("a", "b"), "android", None, False),
        ("android.widget.Button", ("a",), "android", None, False),
        # A browser or autoWebview session reads the page natively; entering would drop it to NATIVE_APP.
        (CSS, ("a", "b"), None, None, False),
    ],
)
def test_count_reports_matches_only_for_a_dom_locator_it_can_read(
    locator, matches, platform, expected, enters_page
):
    source, driver = _source(matches, platform=platform)

    assert source.count(locator) == expected
    assert driver.entered == (1 if enters_page else 0)


def test_a_page_that_cannot_be_attached_to_counts_unknown_not_zero():
    """web_context reports that as E0201, which _count_one would otherwise read as a true 0."""
    source, driver = _source(entering=OpticsError(Code.E0201, message="no web content in front yet"))

    assert source.count(CSS) is None
    assert driver.entered == 1


def test_a_page_that_fails_mid_read_counts_unknown_not_zero():
    source, _ = _source(raises=WebDriverException(msg="no such window: target window already closed"))

    assert source.count(CSS) is None


@pytest.mark.parametrize(
    "lost",
    [
        OpticsError(Code.E0106, message="the session is gone"),
        None,
    ],
    ids=["raised entering the page", "raised reading the page"],
)
def test_count_lets_a_dead_session_through(lost):
    """Swallowing E0106 would report an ended session as a page this source cannot count."""
    gone = OpticsError(Code.E0106, message="the session is gone")
    source, _ = _source(entering=lost, raises=None if lost else gone)

    with pytest.raises(OpticsError) as ended:
        source.count(CSS)
    assert ended.value.code == Code.E0106
