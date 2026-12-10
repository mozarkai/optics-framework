"""Long press, drag and swipe on a local page in headless Chrome, through each web driver with the same suite."""

import asyncio
import os
import pathlib
import shutil
from contextlib import contextmanager

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
GESTURES_URL = (FIXTURE / "gestures.html").as_uri()

DRIVERS = {
    "playwright": """\
  - playwright:
      enabled: true
      capabilities:
        headless: true
        element_timeout_ms: 3000
""",
    "selenium": """\
  - selenium:
      enabled: true
      url: {url}
      capabilities:
        browserName: chrome
        goog:chromeOptions:
          args: ["--headless=new", "--use-mock-keychain"]
        element_timeout_ms: 3000
""",
}

CONFIG = """\
driver_sources:
{driver}elements_sources:
  - {name}_find_element:
      enabled: true
  - {name}_page_source:
      enabled: true
  - {name}_screenshot:
      enabled: true
image_detection:
  - templatematch:
      enabled: true
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Gestures
Gestures,Gestures
Suite Teardown,Close Gestures
"""

# The first locator of review_row finds nothing, so the drop needs the next one.
ELEMENTS = """\
Element_Name,Element_ID,Element_ID_2
review_row,#stale-review-id,Review code
"""


def _require_chromium():
    playwright_api = pytest.importorskip("playwright.async_api")

    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture(params=list(DRIVERS))
def config(request):
    """The project's config.yaml for one web driver, once its browser can start."""
    if request.param == "selenium":
        driver = DRIVERS["selenium"].format(url=request.getfixturevalue("server_url"))
    else:
        _require_chromium()
        driver = DRIVERS["playwright"]
    return CONFIG.format(driver=driver, name=request.param)


def _project(tmp_path, config, steps, page=GESTURES_URL):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Gestures,Launch App,{page}",
        *(f"Gestures,{step}" for step in steps),
        "Close Gestures,Close And Terminate App",
    ]
    files = {
        "config.yaml": config,
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": ELEMENTS,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    shutil.copy(FIXTURE / "grip.png", tmp_path / "test_data" / "grip.png")
    return str(tmp_path)


def test_a_suite_long_presses_and_drags_by_locator_and_by_image(tmp_path, config):
    project = _project(tmp_path, config, [
        "Long Press Element,Hold to edit",
        "Assert Presence,Held: Hold to edit,5",
        "Long Press Element,grip.png",
        "Assert Presence,Held: Ship it,5",
        "Drag Element,Ship it,Write tests",
        'Assert Presence,"Order: Ship it, Write tests, Review code",5',
        "Drag Element,grip.png,${review_row}",
        'Assert Presence,"Order: Write tests, Ship it, Review code",5',
        "Long Press Element,Open help on hold",
        "Switch Window,Gestures",
        "Assert Presence,Released after opening help,5",
    ])
    assert run_project(project, use_printer=False) is True


def test_a_suite_swipes_the_page_and_a_pane_by_point_percentage_and_element(tmp_path, config):
    """Each swipe turns the wheel where it starts, so the page or the pane under that point scrolls by its length."""
    project = _project(tmp_path, config, [
        "Swipe,100,100,down,120",
        "Assert Presence,Page 0 120,5",
        "Swipe,100,100,right,80",
        "Assert Presence,Page 80 120,5",
        "Swipe,100,100,up,120",
        "Assert Presence,Page 80 0,5",
        "Swipe,100,100,left,80",
        "Assert Presence,Page 0 0,5",
        "Swipe From Element,Swipe me,down,80",
        "Assert Presence,Pane 0 80,5",
        "Swipe From Element,Swipe me,right,60",
        "Assert Presence,Pane 60 80,5",
        "Swipe From Element,Swipe the top,down,80",
        "Assert Presence,Top 0 80,5",
        "Swipe From Element,Swipe the small,down,80",
        "Assert Presence,Small 0 80,5",
        "Swipe From Element,Swipe the changing,down,80",
        "Assert Presence,Changing 0 80,5",
        "Swipe From Element,Swipe the skipped,down,80",
        "Assert Presence,Skipped 0 80,5",
        "Assert Presence,Page 0 0,1",
        "Swipe By Percentage,50,50,down,10",
        "Assert Presence,Screens 0% 10%,5",
        "Swipe By Percentage,50,50,right,10",
        "Assert Presence,Screens 10% 10%,5",
    ], page=(FIXTURE / "swipe.html").as_uri())
    assert run_project(project, use_printer=False) is True


def test_a_suite_swipes_a_body_that_scrolls_on_its_own(tmp_path, config):
    """With the root's own overflow set, the body is a scroll pane of its own and a swipe from its content scrolls it,
    while a fixed pane inside it, which the body does not clip, scrolls on its own."""
    project = _project(tmp_path, config, [
        "Swipe From Element,Swipe the body,down,80",
        "Assert Presence,Body 0 80 Fixed 0 0,5",
        "Swipe From Element,Swipe the fixed,down,80",
        "Assert Presence,Body 0 80 Fixed 0 80,5",
    ], page=(FIXTURE / "swipe_body.html").as_uri())
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize(("capabilities", "offered"), [
    pytest.param({}, True, id="a desktop browser"),
    pytest.param({"device": "Desktop Chrome"}, True, id="a desktop profile"),
    pytest.param({"device": "Pixel 7"}, False, id="a phone profile, whose touch screen only taps"),
])
def test_playwright_offers_long_press_and_drag_only_with_a_mouse(capabilities, offered):
    _require_chromium()
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"headless": True, **capabilities}})

    def offers():
        return [driver.supports(name) for name in ("long_press", "drag", "press_element")]

    # An MCP session lists the keywords it offers before it launches the browser.
    assert offers() == [offered, offered, True]
    try:
        driver.launch_app(GESTURES_URL)
        assert offers() == [offered, offered, True]
    finally:
        driver.terminate()


class ChromeOnAPhone:
    """Chrome as ``AppiumWeb`` reaches a phone's browser, without the phone: the page fills the screen, a CSS pixel to
    a screen pixel."""

    def __init__(self, browser):
        self.driver = browser

    @staticmethod
    def native_ui_platform():
        return "android"

    @contextmanager
    def web_context(self, queries=()):
        yield self.driver

    def web_element_screen_rect(self, element):
        rect = self.driver.execute_script("return arguments[0].getBoundingClientRect().toJSON();", element)
        return {key: round(rect[key]) for key in ("x", "y", "width", "height")}


def test_a_phone_page_scrolls_to_an_element_only_while_the_screen_may_move(server_url):
    """A drag finds its target again inside ``holding_view`` once finding the element moved the page."""
    pytest.importorskip("appium")
    from selenium import webdriver

    from optics_framework.common.error import ElementNotFound
    from optics_framework.common.strategies import held_frames, holding_view, one_capture_per_source, read_again
    from optics_framework.engines.elementsources.appium_web import AppiumWeb

    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--use-mock-keychain")
    browser = webdriver.Remote(server_url, options=options)

    def scrolled():
        return browser.execute_script("return window.scrollY;")

    try:
        browser.get((FIXTURE / "rows.html").as_uri())
        web = AppiumWeb(ChromeOnAPhone(browser))
        with one_capture_per_source():
            frames = held_frames()
            row_20 = web.locate("css=#row-20")
            assert (read_again(frames), scrolled() > 0) == (True, True)
            frames, top = held_frames(), scrolled()
            assert (web.locate("css=#row-20"), read_again(frames)) == (row_20, False)
            with holding_view():
                row_21 = web.locate("css=#row-21")
                with pytest.raises(ElementNotFound):
                    web.locate("css=#row-1")
            assert (row_21[1] - row_20[1], scrolled(), read_again(frames)) == (60, top, False)
    finally:
        browser.quit()
