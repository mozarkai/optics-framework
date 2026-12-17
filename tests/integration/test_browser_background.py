"""A headed browser with background: true leaves the front with the app that has it, on macOS."""
import pathlib
import sys
import time

import pytest

pytest.importorskip("playwright")
pytest.importorskip("selenium")

from optics_framework.engines.drivers import mac_front  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402

pytestmark = [
    pytest.mark.black_box,
    pytest.mark.skipif(sys.platform != "darwin", reason="background mode is measured on macOS only"),
]

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
SELENIUM_CAPABILITIES = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--use-mock-keychain"]}}


def _front_is(pid):
    deadline = time.monotonic() + mac_front.START_WATCH_S + 2
    while mac_front.front_pid() != pid and time.monotonic() < deadline:
        time.sleep(0.1)
    return mac_front.front_pid() == pid


# One test for every driver: two headed browsers that start side by side would each read the other as the front app.
def test_a_browser_in_background_mode_leaves_the_front_with_the_app_that_has_it(tmp_path, server_url):
    front = mac_front.front_pid()
    if front is None:
        pytest.skip("this session has no front app to keep")
    drivers = {
        "playwright": ({"background": True}, ["playwright_find_element", "playwright_page_source", "playwright_screenshot"]),
        "selenium": ({**SELENIUM_CAPABILITIES, "background": True}, ["selenium_find_element", "selenium_page_source", "selenium_screenshot"]),
    }
    for driver, (capabilities, sources) in drivers.items():
        settings = {"enabled": True, "capabilities": capabilities, **({"url": server_url} if driver == "selenium" else {})}
        with Optics({
            "driver_sources": [{driver: settings}],
            "elements_sources": [{source: {"enabled": True}} for source in sources],
            "execution_output_path": str(tmp_path / driver),
        }) as optics:
            optics.launch_app((FIXTURE / "tools.html").as_uri())
            assert _front_is(front), f"{driver}: the start of the browser kept the front"
            optics.press_element("Open help")
            assert _front_is(front), f"{driver}: the window that the page opened kept the front"
            optics.switch_window("help")
            optics.assert_presence("Ask a question")
            optics.switch_window("Tools")
            optics.assert_presence("Open help")
            optics.capture_screenshot()
            assert _front_is(front), f"{driver}: the window switch kept the front"
