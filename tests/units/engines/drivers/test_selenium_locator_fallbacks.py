"""A Selenium lookup that also looks for its step's later locators in the same wait (#1654)."""
from types import SimpleNamespace

from optics_framework.common import poll_wait
from optics_framework.engines.drivers import selenium_locator
from tests.units.fakes import FakeTime


class Page:
    """A WebDriver over a page of css-named nodes, each shown on the screen or hidden."""

    def __init__(self, nodes):
        self.nodes = dict(nodes)

    def find_elements(self, by, value):
        return [value] if by == "css selector" and value in self.nodes else []

    def execute_script(self, _script, matches):
        return [self.nodes[match] for match in matches]


def _find(page, element, later, timeout_s=0.0):
    fallbacks = poll_wait.Fallbacks(later)
    driver = SimpleNamespace(require_webdriver=lambda: page)
    return selenium_locator.find(driver, element, timeout_s=timeout_s, fallbacks=fallbacks), fallbacks


def test_a_hidden_node_of_a_later_locator_does_not_end_the_wait():
    # A template of the price is always in the DOM, hidden; the price itself has not rendered yet.
    match, fallbacks = _find(Page({"#price-template": False}), "css=#price", ("css=#price-template",))

    assert match is None
    assert fallbacks.answer is None


def test_a_later_locator_on_the_screen_ends_the_wait():
    match, fallbacks = _find(Page({"#price-now": True}), "css=#price", ("css=#price-now",))

    assert match == "#price-now"
    assert fallbacks.answer == "css=#price-now"


def test_a_later_locator_does_not_win_the_look_after_a_screen_read_found_the_element():
    # OCR finds the element's text on a canvas and ends the wait; the later locator shows up while it reads.
    page = Page({})

    def read_found_it(_pause, _left):
        page.nodes["#summary"] = True
        return True

    with poll_wait.during(read_found_it):
        match, fallbacks = _find(page, "css=#total", ("css=#summary",), timeout_s=5.0)

    assert match is None
    assert fallbacks.answer is None


def test_later_locators_start_no_query_past_the_deadline(monkeypatch):
    # Each query costs a second, so a sweep of the element and 20 absent later locators costs 21 s. The second sweep
    # starts at about 21 s, with 4 s left of a 25 s timeout: it must stop at the deadline, not run 21 s more.
    clock = FakeTime()
    monkeypatch.setattr(selenium_locator, "time", clock)
    monkeypatch.setattr(poll_wait, "time", clock)
    page = Page({})
    find_elements = page.find_elements

    def slow(by, value):
        clock.sleep(1.0)
        return find_elements(by, value)

    page.find_elements = slow
    later = tuple(f"css=#gone-{n}" for n in range(20))

    match, fallbacks = _find(page, "css=#total", later, timeout_s=25.0)

    assert match is None
    assert fallbacks.ran_out
    assert clock.now < 25.0 + 2
