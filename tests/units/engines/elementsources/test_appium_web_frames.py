"""Framed lookups of the Appium web element source, and the probe of a page Android does not list."""
from unittest.mock import MagicMock

from optics_framework.common.web_frames import FrameView
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.elementsources import appium_web
from optics_framework.engines.elementsources.appium_web import AppiumWeb, _Frame

IFRAME = object()
# An iframe at page y=500 whose button shows in the layout viewport (innerHeight 800).
FRAME = _Frame((IFRAME,), FrameView(0, 500, clip=(0, 500, 400, 800)))
BUTTON_PART = [10, 10, 110, 50]  # page y 510..550


def _framed_driver(viewport):
    driver = MagicMock()
    driver.execute_script.side_effect = lambda script, *args: {
        appium_web._FRAMED_RECT_JS: [10, 10, 100, 40, BUTTON_PART],
        appium_web._VISUAL_VIEWPORT_JS: viewport,
    }.get(script)
    return driver


def test_a_framed_match_below_the_visual_viewport_is_not_shown():
    match = MagicMock(is_displayed=lambda: True)
    # The keyboard leaves 400 of the 800 pixels.
    assert AppiumWeb()._shown(_framed_driver([0, 0, 400, 400]), match, FRAME) is False
    assert AppiumWeb()._shown(_framed_driver([0, 0, 400, 800]), match, FRAME) is True
    assert AppiumWeb()._shown(_framed_driver(None), match, FRAME) is True


def test_uncovering_a_framed_element_blurs_the_top_document_too():
    driver, calls = MagicMock(), []
    driver.switch_to.default_content.side_effect = lambda: calls.append("top")
    driver.switch_to.frame.side_effect = lambda iframe: calls.append("frame")
    driver.execute_script.side_effect = lambda script, *args: calls.append(script)
    source = AppiumWeb()
    source._framed_shown = MagicMock(side_effect=[False, True])
    source._uncover_framed(driver, object(), (IFRAME,))
    blur = appium_web._CLOSE_KEYBOARD_JS
    assert calls == [blur, "top", blur, "top", "frame"]


def test_ios_page_selection_skips_a_page_whose_match_is_hidden():
    hidden, shown = MagicMock(is_displayed=lambda: False), MagicMock(is_displayed=lambda: True)
    pages = {"A": hidden, "B": shown}
    chosen = []

    def web_context(holds):
        page = next(name for name in pages if holds(name))
        chosen.append(page)
        raise LookupError  # the page choice is all this test reads

    source = AppiumWeb(MagicMock(web_context=web_context, native_ui_platform=lambda: "ios"))
    source._nth = lambda page, element, query, position: (pages[page], FRAME, 1)
    try:
        source.locate("css=#pay")
    except LookupError:
        pass
    assert chosen == ["B"]


def _unlisted_appium(found):
    appium = Appium.__new__(Appium)
    appium._page_unlisted = True
    appium._in_browser = lambda driver, platform: True
    appium._web_views = lambda driver, platform: [{"x": 0, "y": 0, "width": 400, "height": 800}]
    driver = MagicMock()
    driver.find_elements.return_value = [MagicMock(rect=rect) for rect in found]
    return appium, driver


def test_an_unlisted_page_takes_one_look_for_its_probe_and_does_not_recover_again():
    appium, driver = _unlisted_appium([])
    rects, web_views = appium._native_probe(driver, ("id", "probe"), "android", [0, 0, 100, 100])
    assert (rects, len(web_views), appium._page_unlisted) == ([], 1, True)
    assert driver.find_elements.call_count == 1
    driver.execute_script.assert_not_called()  # no backgroundApp


def test_a_later_page_that_lists_its_probe_clears_the_unlisted_state():
    probe = {"x": 0, "y": 0, "width": 100, "height": 100}
    appium, driver = _unlisted_appium([probe])
    rects, _ = appium._native_probe(driver, ("id", "probe"), "android", [0, 0, 100, 100])
    assert (rects, appium._page_unlisted) == ([probe], False)
