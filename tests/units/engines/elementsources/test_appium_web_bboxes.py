"""``AppiumWeb`` measures the element it matched, so a passing ``css=`` assertion's capture carries a box.

``LocatorStrategy._annotated_screen`` reads ``get_element_bboxes`` off the source that answered and hands
it to ``boxed_frame``; with no boxes ``boxed_frame`` returns None and the saved capture is a bare
screenshot. On an Android mobile web session ``AppiumWeb`` is the only source that answers ``css=``, so
there is no second source to measure the element instead.

Everything runs against the in-process fake Appium server, with no device and no browser. The one thing
the fake cannot do is find the native probe that ``Appium._web_transform`` measures the page with, so the
transform is pinned to a known one here; the emulator run on the pull request covers the real probe.
"""
import numpy as np
import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import boxed_frame
from optics_framework.engines.drivers.appium import Appium, _PageTransform, _WEB_RECT_JS
from optics_framework.engines.elementsources.appium_web import AppiumWeb
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

CHROME = "com.android.chrome"
# CSS pixel boxes, as getBoundingClientRect reports them. Two nodes carry id="checkout"; the first is
# the one locate() acts on without an index, so it is the one that must be measured.
CART_PAGE = """<html><body>
  <button id="checkout" x="20" y="30" width="100" height="40">Place order</button>
  <div id="basket" x="0" y="100" width="320" height="200"></div>
  <button id="checkout" x="5" y="400" width="80" height="20">Place order</button>
</body></html>"""
CHROME_CONTEXTS = [
    {"webviewName": f"WEBVIEW_{CHROME}", "info": {"Android-Package": CHROME},
     "pages": [{"url": "https://shop.test/cart"}]},
]
ONE_TAB = {"window_handles": ["tab-1"], "current_window_handle": "tab-1"}
# Chrome's toolbar is 120 screen pixels tall and the page draws at 3 screen pixels per CSS pixel, so a
# CSS box at (20, 30) sized 100x40 sits at (0 + 20*3, 120 + 30*3) = (60, 210), sized 300x120.
PAGE_IN_SCREEN = _PageTransform(0.0, 120.0, 3.0, 3.0, {"x": 0, "y": 120, "width": 1080, "height": 2280})
CHECKOUT_BOX = ((60, 210), (360, 330))
# (0, 100) sized 320x200 maps to (0 + 0*3, 120 + 100*3) = (0, 420), sized 960x600.
BASKET_BOX = ((0, 420), (960, 1020))
# A node the page gives no layout box, as display:none does. Its centre is its origin, which sits inside
# the web view, so the web-view check passes and the measurement comes back zero-sized.
NO_LAYOUT_BOX_PAGE = """<html><body>
  <span id="banner" x="40" y="60" width="0" height="0">Sale</span>
</body></html>"""
# A web view too small to hold the element's centre: the page cannot say where it is on the screen.
PAGE_OFF_SCREEN = _PageTransform(0.0, 120.0, 3.0, 3.0, {"x": 0, "y": 120, "width": 10, "height": 10})
GREEN = (0, 255, 0)


def _rect_of(element):
    """What ``_WEB_RECT_JS`` returns for a node of the fake page: its CSS box."""
    box = element.rect
    return [box["x"], box["y"], box["width"], box["height"]]


@pytest.fixture
def chrome(monkeypatch):
    """``AppiumWeb`` over a started Android session showing Chrome, and the fake server behind it."""
    def on(answers=None, transform=PAGE_IN_SCREEN, page=CART_PAGE):
        monkeypatch.setattr(Appium, "_web_transform", lambda self, driver: transform)
        server = AppiumServer(
            answers={"mobile: getContexts": CHROME_CONTEXTS, _WEB_RECT_JS: _rect_of, **ONE_TAB, **(answers or {})},
            page=page,
        )
        driver = started_driver(
            monkeypatch, server,
            {"platformName": "Android", "automationName": "UiAutomator2", "appium:appPackage": CHROME},
        )
        return AppiumWeb(driver), server
    return on


def test_each_dom_locator_is_measured_where_the_page_draws_it_on_the_screen(chrome):
    web, _ = chrome()

    boxes = web.get_element_bboxes(["css=#checkout", "css=#promo", "xpath=//*[@id='basket']"])

    assert boxes == [CHECKOUT_BOX, None, BASKET_BOX]


def test_an_already_located_node_of_the_page_measures_to_the_same_box(chrome):
    """The box the action keywords' capture draws: they pass the handle they already found."""
    web, server = chrome()
    checkout = server.nodes(AppiumBy.CSS_SELECTOR, "#checkout")[0]

    assert web.get_bbox_for_element(checkout) == CHECKOUT_BOX


def test_a_passing_assertion_s_capture_carries_a_green_box_around_the_match(chrome):
    """The whole point: boxed_frame has boxes to draw, so the saved evidence is not a bare screenshot."""
    web, _ = chrome()
    # The window the fake reports is 1000x2000, so the frame needs no rescaling and the box lands as measured.
    frame = np.zeros((2000, 1000, 3), dtype=np.uint8)

    boxed = boxed_frame(frame, web, lambda: web.get_element_bboxes(["css=#checkout"]))

    assert boxed is not None
    assert tuple(boxed[210, 60]) == GREEN, "the top left corner of the match is not drawn"
    assert tuple(boxed[330, 360]) == GREEN, "the bottom right corner of the match is not drawn"
    assert not boxed[270, 210].any(), "the box is filled in rather than outlined"
    assert not boxed[1500, 800].any(), "something is drawn away from the match"


def test_the_screen_is_left_as_it_is_when_nothing_can_be_measured(chrome):
    """``_annotated_screen`` keeps a plain copy of the frame rather than failing the keyword that passed."""
    web, _ = chrome(answers={"mobile: getContexts": []})
    frame = np.zeros((2000, 1000, 3), dtype=np.uint8)

    assert boxed_frame(frame, web, lambda: web.get_element_bboxes(["css=#checkout"])) is None


@pytest.mark.parametrize("locator", ["Place order", "android.widget.Button"])
def test_a_locator_this_source_cannot_read_is_unmeasured_and_never_enters_the_page(chrome, locator):
    """Measuring a text or native locator here would answer for a page that does not hold the element."""
    web, server = chrome()

    assert web.get_element_bboxes([locator]) == [None]
    assert server.commands("context") == []


def test_a_page_that_cannot_be_attached_to_is_unmeasured(chrome):
    """``web_context`` reports a screen with no automatable web content as ``E0201``."""
    web, _ = chrome(answers={"mobile: getContexts": []})

    assert web.get_element_bboxes(["css=#checkout"]) == [None]


def test_an_element_the_page_places_outside_its_own_web_view_is_unmeasured(chrome):
    """``web_element_screen_rect`` refuses it with ``E0201``: a wrong box would mislead the report."""
    web, _ = chrome(transform=PAGE_OFF_SCREEN)

    assert web.get_element_bboxes(["css=#checkout"]) == [None]


def test_measuring_lets_a_dead_session_through(chrome):
    """Swallowing the drop would report an ended session as a page that merely cannot be measured."""
    web, _ = chrome(answers={"window_handles": InvalidSessionIdException("A session is either terminated or not started")})

    with pytest.raises(OpticsError) as ended:
        web.get_element_bboxes(["css=#checkout"])
    assert ended.value.code == Code.E0106


def test_an_element_the_page_gives_no_layout_box_is_unmeasured(chrome):
    """A zero-sized rect would mark a point on the capture, which reads as a box around nothing."""
    web, _ = chrome(page=NO_LAYOUT_BOX_PAGE)

    assert web.get_element_bboxes(["css=#banner"]) == [None]


def test_the_boxes_keep_the_coordinate_space_the_screenshot_is_scaled_from(chrome):
    """Screen points, the space ``scale_bboxes_for_screenshot`` converts from, not the page's CSS pixels."""
    web, _ = chrome()
    frame = np.zeros((4000, 2000, 3), dtype=np.uint8)

    # The fake window is 1000x2000 and the frame is twice that on both axes, so every coordinate doubles.
    assert utils.scale_bboxes_for_screenshot(web.get_element_bboxes(["css=#checkout"]), web, frame) == [
        ((120, 420), (720, 660))
    ]
