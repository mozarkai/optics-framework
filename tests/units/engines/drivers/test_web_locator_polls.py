"""The web locators' poll loop: when a screen read ends the wait early, the page is looked at once more, so a page
element that appeared while OCR was reading still wins over the read (#843)."""
from types import SimpleNamespace

import pytest

from optics_framework.common import poll_wait
from optics_framework.engines.drivers import playwright_locator, selenium_locator
from tests.units.fakes import FakeTime

@pytest.fixture
def clock(monkeypatch):
    fake = FakeTime()
    for module in (poll_wait, playwright_locator, selenium_locator):
        monkeypatch.setattr(module, "time", fake)
    return fake


class Page:
    """A page that gets its ``Pay`` button when ``appear`` is set, and counts the queries made of it."""

    def __init__(self):
        self.button, self.queries = None, 0

    def query(self):
        self.queries += 1
        return [self.button] if self.button else []


def _selenium(page):
    webdriver = SimpleNamespace(find_elements=lambda by, value: page.query())
    return lambda: selenium_locator.find(SimpleNamespace(require_webdriver=lambda: webdriver), "Pay", timeout_s=10.0)


def _playwright(page, monkeypatch):
    driver = SimpleNamespace(page=object(), run=None)
    monkeypatch.setattr(playwright_locator, "candidates", lambda p, element, exact=False: ["Pay"])
    monkeypatch.setattr(playwright_locator, "_first_match", lambda options, *rest: ((page.query() or [None])[0], 1))
    return lambda: playwright_locator.find(driver, "Pay", timeout_s=10.0)


@pytest.fixture(params=["selenium", "playwright"])
def web(request, clock, monkeypatch):
    page = Page()
    return page, _selenium(page) if request.param == "selenium" else _playwright(page, monkeypatch)


def test_a_page_element_that_appears_while_the_screen_is_read_still_wins(web):
    page, find = web

    def read_finds_it(pause, left):
        page.button = "the Pay button"  # it appeared while OCR was reading
        return True

    with poll_wait.during(read_finds_it):
        assert find() == "the Pay button"


def test_when_the_screen_read_found_it_and_the_page_has_nothing_the_lookup_ends_after_one_more_look(web):
    page, find = web
    first_look = []

    def read_finds_it(pause, left):
        first_look.append(page.queries)
        return True

    with poll_wait.during(read_finds_it):
        assert find() is None

    assert page.queries == 2 * first_look[0]  # the first look, then exactly one more after the read
