"""A Playwright lookup that also looks for its step's later locators in the same wait (#1654)."""
from types import SimpleNamespace

from optics_framework.common import poll_wait
from optics_framework.engines.drivers import playwright_locator


def test_a_later_locator_does_not_win_the_look_after_a_screen_read_found_the_element(monkeypatch):
    # OCR finds the element's text on a canvas and ends the wait; the later locator shows up while it reads.
    shown = set()
    monkeypatch.setattr(
        playwright_locator, "_first_in_frames", lambda _page, element, *_rest: (element, 1) if element in shown else (None, 0)
    )

    def read_found_it(_pause, _left):
        shown.add("css=#summary")
        return True

    fallbacks = poll_wait.Fallbacks(("css=#summary",))
    driver = SimpleNamespace(page=object(), run=None)
    with poll_wait.during(read_found_it):
        match = playwright_locator.find(driver, "css=#total", timeout_s=5.0, fallbacks=fallbacks)

    assert match is None
    assert fallbacks.answer is None
