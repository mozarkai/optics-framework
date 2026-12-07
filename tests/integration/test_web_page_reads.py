"""One look at a web page reads it once for both of a driver's element sources, in a real browser.

Between the two reads of a look the test changes the page itself, as an app's own script would, without an Optics
action: a held read still shows the page as it was, and a new read shows the change.
"""
import asyncio
import os
import pathlib
import re
import time

import pytest

from optics_framework.common.page_reads import one_page_read
from optics_framework.common.strategies import changing_screen
from optics_framework.optics import Optics

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
LIVE_FEED = (FIXTURE / "live_feed.html").as_uri()
STORE = (FIXTURE / "index.html").as_uri()
TICK = re.compile(r"Tick (\d+)")


def _playwright(_):
    playwright_api = pytest.importorskip("playwright.async_api")

    async def launch():
        async with playwright_api.async_playwright() as pw:
            await (await pw.chromium.launch(headless=True)).close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")
    return {"playwright": {"enabled": True, "capabilities": {"headless": True}}}, "playwright"


def _selenium(request):
    url = request.getfixturevalue("server_url")
    return {"selenium": {"enabled": True, "url": url, "capabilities": {
        "browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]},
        "timeouts": {"pageLoad": 30000}}}}, "selenium"


@pytest.fixture(params=[_playwright, _selenium], ids=["playwright", "selenium"])
def browser(request):
    driver_entry, name = request.param(request)
    optics = Optics()
    optics.setup(config={"driver_sources": [driver_entry], "elements_sources": [
        {f"{name}_find_element": {"enabled": True}}, {f"{name}_page_source": {"enabled": True}}]})
    optics.launch_app(LIVE_FEED)
    yield optics, name
    optics.quit()


def _ticks_listed(optics):
    return [int(m.group(1)) for row in optics.get_interactive_elements() if (m := TICK.fullmatch(row.get("text") or ""))]


def _tick_in_source(optics):
    return int(TICK.search(optics.capture_pagesource()["page_source"]).group(1))


def _driver(optics):
    return optics.session_manager.get_session(optics.session_id).driver.current_instance


def _page_ticks(optics, name):
    """The page's own script moves the tick on; Optics takes no action."""
    _evaluate(optics, name, "document.getElementById('tick').textContent = 'Tick 1'")


def _evaluate(optics, name, script):
    driver = _driver(optics)
    if name == "playwright":
        driver.run(driver.page.evaluate(script))
    else:
        driver.require_webdriver().execute_script(script)


def _an_action():
    with changing_screen():
        pass


@pytest.mark.parametrize(("held", "action", "captured"), [
    pytest.param(True, False, 0, id="one look keeps one moment"),
    pytest.param(True, True, 1, id="an action inside the look reads again"),
    pytest.param(False, False, 1, id="outside a look every call reads"),
])
def test_the_page_source_of_a_look_shows_the_moment_its_element_list_read(browser, held, action, captured):
    optics, name = browser

    def look():
        listed = _ticks_listed(optics)
        _page_ticks(optics, name)
        if action:
            _an_action()
        return listed, _tick_in_source(optics)

    if held:
        with one_page_read():
            seen = look()
    else:
        seen = look()
    assert seen == ([0], captured)


def test_an_element_listing_refreshes_source_that_has_no_measured_rows(browser):
    """Source-only capture cannot provide a label paired with the replacement button's current bounds."""
    optics, name = browser
    with one_page_read():
        captured = _tick_in_source(optics)
        _page_ticks(optics, name)
        listed = _ticks_listed(optics)
        later = _tick_in_source(optics)
    assert captured == 0
    assert listed == [1]
    assert later == 1


def test_a_held_read_lists_and_serialises_the_page_as_a_new_read_does(browser):
    """Frames and shadow roots come through a held read as they do through any read of the same still page."""
    optics, name = browser
    fresh = (optics.get_interactive_elements(), optics.capture_pagesource()["page_source"])
    with one_page_read():
        held = (optics.get_interactive_elements(), optics.capture_pagesource()["page_source"])
    texts = {row.get("text") for row in held[0]}
    assert held == fresh
    if name == "playwright":
        assert {"Shadow pay", "Accept terms"} <= texts
        assert "<optics-frame>" in held[1]


def test_a_held_element_list_keeps_the_bounds_that_go_with_its_labels(browser):
    optics, name = browser

    def tick_row():
        return next(row for row in optics.get_interactive_elements() if TICK.fullmatch(row.get("text") or ""))

    with one_page_read():
        initial = tick_row()
        _evaluate(optics, name, """(() => {
            const old = document.querySelector('#tick');
            const replacement = old.cloneNode();
            replacement.textContent = 'Tick 1';
            replacement.style.marginLeft = '100px';
            old.replaceWith(replacement);
        })()""")
        again = tick_row()

    latest = tick_row()
    assert again == initial
    assert latest["text"] == "Tick 1"
    assert latest["bounds"]["x1"] > again["bounds"]["x1"]


def test_a_tab_that_opens_during_a_look_is_read_on_its_own(browser):
    optics, name = browser
    driver = _driver(optics)
    if name == "selenium":
        webdriver = driver.require_webdriver()
        first = webdriver.current_window_handle
        webdriver.switch_to.new_window("tab")
        webdriver.get(STORE)
        webdriver.switch_to.window(first)
        with one_page_read():
            assert _tick_in_source(optics) == 0
            _page_ticks(optics, name)
            optics.switch_window("Optics Store")
            assert "Optics Store" in optics.capture_pagesource()["page_source"]
            optics.close_window()
            assert _tick_in_source(optics) == 1
        return
    feed = driver.page
    with one_page_read():
        assert "Live feed" in optics.capture_pagesource()["page_source"]
        driver.run(feed.evaluate(f"window.open({STORE!r}, '_blank')"))
        deadline = time.monotonic() + 10
        while driver.page is feed and time.monotonic() < deadline:
            time.sleep(0.05)
        driver.run(driver.page.wait_for_load_state())
        assert "Live feed" not in optics.capture_pagesource()["page_source"]
