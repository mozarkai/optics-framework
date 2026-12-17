"""A headed browser with background: true leaves the front with the app that has it, on macOS."""
import contextlib
import sys
import time

import pytest

pytest.importorskip("playwright")
pytest.importorskip("selenium")

from optics_framework.engines.drivers import mac_front  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.integration.test_chrome_bridge_e2e import running_bridge  # noqa: E402

pytestmark = [
    pytest.mark.black_box,
    pytest.mark.skipif(sys.platform != "darwin", reason="background mode is measured on macOS only"),
]

SELENIUM_CAPABILITIES = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--use-mock-keychain"]}}


def _front_is(pid):
    deadline = time.monotonic() + mac_front.START_WATCH_S + 2
    while mac_front.front_pid() != pid and time.monotonic() < deadline:
        time.sleep(0.1)
    return mac_front.front_pid() == pid


@contextlib.contextmanager
def _extension_browser(chromium_binary, site, front):
    """A headed browser with the Optics extension, behind the app in front as a user's browser would be."""
    with running_bridge(chromium_binary, site, headless=False) as bridge:
        # Its start takes the front; one give-back then puts it behind, as a click on the other app would, and watches nothing after.
        _front_is(bridge.chrome.pid)
        mac_front.give_front_back(bridge.chrome.pid, 0, front, owner=bridge.chrome)
        yield


# One test for every driver: two headed browsers that start side by side would each read the other as the front app.
def test_a_browser_in_background_mode_leaves_the_front_with_the_app_that_has_it(tmp_path, chromedriver_url, fixture_site, chromium_binary):
    front = mac_front.front_pid()
    if front is None:
        pytest.skip("this session has no front app to keep")
    drivers = {
        "playwright": ({"background": True}, ["playwright_find_element", "playwright_page_source", "playwright_screenshot"]),
        "selenium": ({**SELENIUM_CAPABILITIES, "background": True}, ["selenium_find_element", "selenium_page_source", "selenium_screenshot"]),
        "chrome": ({"background": True, "auto_launch": False, "trusted_input": True}, ["chrome_screen"]),
    }
    if chromedriver_url is None:
        drivers.pop("selenium")
    for driver, (capabilities, sources) in drivers.items():
        settings = {"enabled": True, "capabilities": capabilities, **({"url": chromedriver_url} if driver == "selenium" else {})}
        browser = _extension_browser(chromium_binary, fixture_site, front) if driver == "chrome" else contextlib.nullcontext()
        with browser, Optics({
            "driver_sources": [{driver: settings}],
            "elements_sources": [{source: {"enabled": True}} for source in sources],
            "execution_output_path": str(tmp_path / driver),
        }) as optics:
            assert _front_is(front), f"{driver}: the browser kept the front before the run"
            optics.launch_app(f"{fixture_site}/tools.html")
            assert _front_is(front), f"{driver}: the start of the browser kept the front"
            optics.press_element("Open help")
            assert _front_is(front), f"{driver}: the window that the page opened kept the front"
            optics.switch_window("help")
            optics.assert_presence("Ask a question")
            optics.switch_window("Tools")
            optics.assert_presence("Open help")
            optics.capture_screenshot()
            assert _front_is(front), f"{driver}: the window switch kept the front"
