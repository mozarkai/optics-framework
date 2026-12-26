"""What the on-screen error check reads from a web page: what the browser shows, not what the page source holds."""
import pathlib

import pytest

from optics_framework.optics import Optics

pytestmark = pytest.mark.black_box

PAGE = (pathlib.Path(__file__).parent / "web_fixture" / "error_screen.html").as_uri()
SHOWN = {"Payment failed", "Visible fault", "Shadow fault", "Slotted fault", "Pill fault", "Listed fault"}
NOT_SHOWN = {
    "Title fault", "Stylesheet fault", "Faded fault", "Invisible fault", "Folded fault", "Option fault", "Typed fault",
    "Network fault", "Hidden shadow fault", "Hidden frame fault", "Button fault", "404",
}


@pytest.fixture
def in_playwright(chromium):
    return {"playwright": {"enabled": True, "capabilities": {"headless": True}}}


@pytest.fixture
def in_selenium(server_url):
    pytest.importorskip("selenium")
    return {"selenium": {"enabled": True, "url": server_url,
                         "capabilities": {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}}}


@pytest.mark.parametrize("browser, source, frames", [
    ("in_playwright", "playwright_find_element", {"Frame fault"}), ("in_playwright", "playwright_page_source", {"Frame fault"}),
    ("in_selenium", "selenium_find_element", set()), ("in_selenium", "selenium_page_source", set()),
])
def test_only_what_the_browser_shows_is_an_on_screen_error(request, tmp_path, browser, source, frames):
    driver = request.getfixturevalue(browser)
    optics = Optics({
        "driver_sources": [driver], "elements_sources": [{source: {"enabled": True}}], "execution_output_path": str(tmp_path),
    })
    try:
        optics.launch_app(PAGE)
        optics.add_error_definitions({f"E{i}": {"match_string": text} for i, text in enumerate(sorted(SHOWN | NOT_SHOWN | {"Frame fault"}))})
        found = {error["match_string"] for error in optics.capture_and_detect()}
    finally:
        optics.quit()
    assert found == SHOWN | frames
