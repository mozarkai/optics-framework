"""A Selenium lookup that also looks for its step's later locators in the same wait (#1654)."""
from types import SimpleNamespace

from optics_framework.common import poll_wait
from optics_framework.engines.drivers import selenium_locator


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
