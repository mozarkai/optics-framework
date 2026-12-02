"""After typing on Android, a web element at the end of the page is measured only once the field gives up focus.

Android raises the on-screen keyboard seconds after typing ends, and Chrome's autofill bar covers the bottom of the
page until then, so a target measured while the field still has focus is tapped where the keyboard lands.
"""
import pathlib

import pytest
from playwright import sync_api

from optics_framework.engines.drivers.appium import _PROBE_JS, _WEB_RECT_JS
from optics_framework.engines.elementsources.appium_web import (
    _CENTER_IN_VIEWPORT_JS, _CLOSE_KEYBOARD_JS, _KEYBOARD_TO_COME_JS, _SCROLL_INTO_VIEW_JS, _TEXT_REACH_AND_STATE_JS,
    AppiumWeb,
)
from tests.units.fake_appium import AppiumServer, started_driver

SHOP = pathlib.Path(__file__).parents[3] / "integration" / "mobile_web_fixture" / "index.html"
ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.android.chrome"}
NATIVE = "NATIVE_APP"
PHONE = {"viewport": {"width": 412, "height": 915}, "is_mobile": True, "has_touch": True}


@pytest.fixture(scope="module")
def phone_page():
    """The journeys' shop page on a phone-sized Chromium: a sign-in form at the end of a tall page."""
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as error:
            pytest.skip(f"Chromium is not installed for Playwright: {error}")
        page = browser.new_page(**PHONE)
        page.goto(SHOP.as_uri())
        yield page
        browser.close()


def run(page, script, selector):
    """``script`` as a WebDriver client runs it, with the element ``selector`` finds as ``arguments[0]``."""
    return page.evaluate("([script, element]) => new Function(script).call(null, element)",
                         [script, page.query_selector(selector)])


def test_a_focused_field_will_raise_the_keyboard_over_a_button_at_the_end_of_the_page(phone_page):
    phone_page.focus("#email")
    run(phone_page, _SCROLL_INTO_VIEW_JS, "button[type=submit]")
    assert run(phone_page, _CENTER_IN_VIEWPORT_JS, "button[type=submit]") is True
    assert run(phone_page, _KEYBOARD_TO_COME_JS, "button[type=submit]") is True
    run(phone_page, _CLOSE_KEYBOARD_JS, "button[type=submit]")
    assert run(phone_page, _KEYBOARD_TO_COME_JS, "button[type=submit]") is False


def test_the_field_itself_and_a_target_above_the_keyboard_keep_the_focus(phone_page):
    phone_page.focus("#email")
    run(phone_page, _SCROLL_INTO_VIEW_JS, "#email")
    assert run(phone_page, _KEYBOARD_TO_COME_JS, "#email") is False
    run(phone_page, _SCROLL_INTO_VIEW_JS, "h1")
    assert run(phone_page, _KEYBOARD_TO_COME_JS, "h1") is False


SUGGESTION = """<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body { margin: 0; height: 2400px; } #search { position: fixed; top: 55vh; } #choice { position: fixed; top: 65vh; }</style>
<input id="search"><button id="choice">Choice</button>
<script>document.querySelector("#search").onblur = () => document.querySelector("#choice").remove();</script>"""


def test_a_suggestion_low_on_a_page_that_scrolls_on_keeps_its_field_focused(phone_page):
    page = phone_page.context.browser.new_page(**PHONE)
    try:
        page.set_content(SUGGESTION)
        page.focus("#search")
        run(page, _SCROLL_INTO_VIEW_JS, "#choice")
        assert run(page, _CENTER_IN_VIEWPORT_JS, "#choice") is True
        assert run(page, _KEYBOARD_TO_COME_JS, "#choice") is False
    finally:
        page.close()


def chrome_with_form(keyboard_to_come):
    """Chrome on a 1080 x 2400 phone, its page in a web view below the toolbar, the sign-in button low on the page."""
    def probe(label):
        server.page = server.page.replace("</hierarchy>", f'<p content-desc="{label}" bounds="[0,275][1080,2274]"/></hierarchy>')
        return [0, 0, 411, 761]

    server = AppiumServer({
        "current_package": "com.android.chrome", "current_context": "CHROMIUM", "contexts": [NATIVE],
        "window_handles": ["tab"], "current_window_handle": "tab", "context": None,
        "mobile: getContexts": [{"webviewName": "CHROMIUM", "pages": [{"url": "https://shop.test"}],
                                 "info": {"Android-Package": "com.android.chrome"}}],
        _CENTER_IN_VIEWPORT_JS: True, _KEYBOARD_TO_COME_JS: keyboard_to_come, _CLOSE_KEYBOARD_JS: None, _PROBE_JS: probe,
        _WEB_RECT_JS: [24, 690, 363, 46], _TEXT_REACH_AND_STATE_JS: ["Sign in", True, True, False],
    }, page='<hierarchy><html><input id="email"/><button id="go"/></html>'
            '<w class="android.webkit.WebView" bounds="[0,275][1080,2274]"/></hierarchy>')
    return server


def page_scripts(server):
    return [entry[0] for entry in server.log if entry[0] in (_CLOSE_KEYBOARD_JS, _WEB_RECT_JS)]


def test_android_blurs_the_field_before_it_measures_a_target_the_keyboard_will_cover(monkeypatch):
    server = chrome_with_form(keyboard_to_come=True)
    point = AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
    assert point is not None
    assert not point.covered
    assert page_scripts(server)[:2] == [_CLOSE_KEYBOARD_JS, _WEB_RECT_JS]


def test_android_leaves_the_field_focused_when_no_keyboard_will_cover_the_target(monkeypatch):
    server = chrome_with_form(keyboard_to_come=False)
    AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
    assert _CLOSE_KEYBOARD_JS not in page_scripts(server)
    assert _WEB_RECT_JS in page_scripts(server)
