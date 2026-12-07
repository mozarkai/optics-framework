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
    script = "document.getElementById('tick').textContent = 'Tick 1'"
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


def test_a_page_source_that_did_not_wait_for_the_page_to_settle_is_not_reused_where_settling_is_needed(browser):
    """Playwright's page-source source waits for the page to settle and its find-element source does not, so a capture
    by the find-element source is read again for the element list; Selenium's two sources read alike and share it."""
    optics, name = browser
    with one_page_read():
        captured = _tick_in_source(optics)
        _page_ticks(optics, name)
        listed = _ticks_listed(optics)
        later = _tick_in_source(optics)
    expected_tick = 1 if name == "playwright" else 0
    assert captured == 0
    assert listed == [expected_tick]
    assert later == expected_tick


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
