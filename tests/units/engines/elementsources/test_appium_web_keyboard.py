"""On Android, a web element is measured after Android has raised its keyboard, once per interaction with the field.

Android raises the on-screen keyboard seconds after typing ends, with no sign that it is on its way, so a target
measured meanwhile is tapped where the keyboard lands. The page scripts run in Chromium with a stand-in visual viewport,
whose height drops as a keyboard's would; Chromium on a desktop raises no keyboard of its own.
"""
import pytest
from playwright import sync_api
from selenium.common.exceptions import WebDriverException

from optics_framework.common.strategies import held_frames, holding_view, one_capture_per_source, read_again
from optics_framework.engines.drivers.appium import _PROBE_JS, _WEB_RECT_JS
from optics_framework.engines.elementsources.appium_web import (
    _ANDROID_KEYBOARD_DUE_JS, _ANDROID_KEYBOARD_SETTLE_JS, _CENTER_IN_VIEWPORT_JS, _TEXT_REACH_AND_STATE_JS, AppiumWeb,
)
from tests.units.fake_appium import AppiumServer, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.android.chrome"}
FORM = """<input id="field"><input id="other"><input id="agree" type="checkbox">
<button id="target" style="position: fixed; top: 300px; left: 10px; width: 100px; height: 30px">Target</button>
<script>
  window.viewport = {width: 400, height: 900, offsetLeft: 0, offsetTop: 0, pageLeft: 0, pageTop: 0, scale: 1};
  Object.defineProperty(window, 'visualViewport', {configurable: true, get: () => window.viewport});
</script>"""
KEYBOARD_UP = "window.viewport.height = 500"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as error:
            pytest.skip(f"Chromium is not installed for Playwright: {error}")
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    """A 400 x 900 page whose field has focus and no keyboard yet."""
    page = browser.new_page(viewport={"width": 400, "height": 900})
    page.set_content(FORM)
    page.focus("#field")
    yield page
    page.close()


def due(page, selector="#target"):
    return page.evaluate("([script, target]) => new Function(script).call(null, target)",
                         [_ANDROID_KEYBOARD_DUE_JS, page.query_selector(selector)])


def settle(page, cap_ms=3000, quiet_ms=500):
    """The wait as WebDriver's executeAsync runs it, its callback last."""
    return page.evaluate(
        "([script, target, cap, quiet]) => new Promise(done => new Function(script).call(null, target, cap, quiet, done))",
        [_ANDROID_KEYBOARD_SETTLE_JS, page.query_selector("#target"), cap_ms, quiet_ms],
    )


def test_a_late_keyboard_is_waited_for_then_the_page_must_hold_still(page):
    page.evaluate(f"setTimeout(() => {{ {KEYBOARD_UP} }}, 300)")
    result = settle(page)
    assert result["reason"] == "settled"
    assert result["ms"] >= 300 + 500
    assert result["moved"] is True, "what a screen showed before the keyboard is stale"


def test_no_keyboard_ends_the_wait_as_a_timeout_not_as_settled(page):
    result = settle(page, cap_ms=600)
    assert (result["reason"], result["moved"]) == ("timeout", False)
    assert result["ms"] >= 600


def test_a_keyboard_already_up_and_still_moves_nothing(page):
    page.evaluate(KEYBOARD_UP)
    result = settle(page)
    assert (result["reason"], result["moved"]) == ("settled", False)


def test_a_keyboard_already_up_still_waits_for_the_target_s_size_to_hold_still(page):
    page.evaluate(KEYBOARD_UP)
    page.evaluate("""() => { let steps = 0; const grow = setInterval(() => {
        const t = document.querySelector('#target'); t.style.width = (parseFloat(t.style.width) + 10) + 'px';
        if (++steps === 12) clearInterval(grow); }, 50); }""")
    result = settle(page)
    assert (result["reason"], result["moved"]) == ("settled", True)
    assert page.locator("#target").bounding_box()["width"] == 220


def test_each_interaction_with_the_field_is_waited_for_once(page):
    page.evaluate(KEYBOARD_UP)
    assert due(page) is True
    settle(page)
    assert due(page) is False, "a repeated lookup must not spend the wait again"
    page.focus("#other")
    page.focus("#field")
    assert due(page) is True, "focusing the field again can raise the keyboard again"
    settle(page)
    page.evaluate("document.querySelector('#field').dispatchEvent(new Event('input', {bubbles: true}))")
    assert due(page) is True, "typing again can raise the keyboard again"


def test_typing_during_a_wait_arms_another(page):
    page.evaluate(KEYBOARD_UP)
    assert due(page) is True
    page.evaluate("setTimeout(() => document.querySelector('#field').dispatchEvent(new Event('input', {bubbles: true})), 100)")
    assert settle(page)["reason"] == "settled"
    assert due(page) is True


def test_no_wait_for_the_field_itself_or_without_a_typing_field_in_focus(page):
    assert due(page, "#field") is False
    page.focus("#agree")
    assert due(page) is False
    page.evaluate("document.activeElement.blur()")
    assert due(page) is False


def chrome_with_form(**answers):
    """Chrome on a 1080 x 2400 phone, its page in a web view below the toolbar, a field focused above a button."""
    def probe(label):
        server.page = server.page.replace("</hierarchy>", f'<p content-desc="{label}" bounds="[0,275][1080,2274]"/></hierarchy>')
        return [0, 0, 411, 761, [0, 0, 411, 761, 1080 / 411]]

    server = AppiumServer({
        "current_package": "com.android.chrome", "current_context": "CHROMIUM", "contexts": ["NATIVE_APP"],
        "window_handles": ["tab"], "current_window_handle": "tab", "context": None,
        "mobile: getContexts": [{"webviewName": "CHROMIUM", "pages": [{"url": "https://shop.test"}],
                                 "info": {"Android-Package": "com.android.chrome"}}],
        _CENTER_IN_VIEWPORT_JS: True, _PROBE_JS: probe, _WEB_RECT_JS: [24, 690, 363, 46],
        _TEXT_REACH_AND_STATE_JS: ["Sign in", True, True, False], _ANDROID_KEYBOARD_DUE_JS: True,
        _ANDROID_KEYBOARD_SETTLE_JS: {"reason": "settled", "ms": 1500, "moved": True},
        "getTimeouts": {"value": {"script": 5000}},
        **answers,
    }, page='<hierarchy><html><input id="email"/><button id="go"/></html>'
            '<w class="android.webkit.WebView" bounds="[0,275][1080,2274]"/></hierarchy>')
    return server


def steps(server):
    names = {_ANDROID_KEYBOARD_SETTLE_JS: "wait", _WEB_RECT_JS: "measure"}
    return [names.get(entry[0], entry[0]) + (f" {entry[1]['script']}" if entry[0] == "setTimeouts" else "")
            for entry in server.log if entry[0] in ("getTimeouts", "setTimeouts", *names)]


def test_android_measures_the_target_after_the_wait_and_restores_a_short_script_timeout(monkeypatch):
    server = chrome_with_form()
    assert AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go") is not None
    assert steps(server)[:5] == ["getTimeouts", "setTimeouts 16000", "wait", "setTimeouts 5000", "measure"]


def test_a_failed_wait_restores_the_script_timeout_and_the_target_is_still_measured(monkeypatch):
    server = chrome_with_form(**{_ANDROID_KEYBOARD_SETTLE_JS: WebDriverException("javascript error: document unloaded")})
    assert AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go") is not None
    assert steps(server)[:5] == ["getTimeouts", "setTimeouts 16000", "wait", "setTimeouts 5000", "measure"]


@pytest.mark.parametrize("script_timeout", [30000, None])
def test_a_script_timeout_long_enough_or_unlimited_is_left_alone(monkeypatch, script_timeout):
    server = chrome_with_form(getTimeouts={"value": {"script": script_timeout}})
    AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
    assert steps(server)[:3] == ["getTimeouts", "wait", "measure"]


def test_no_wait_when_none_is_due(monkeypatch):
    server = chrome_with_form(**{_ANDROID_KEYBOARD_DUE_JS: False})
    AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
    assert steps(server)[:1] == ["measure"]


@pytest.mark.parametrize(("wait", "dropped"), [
    pytest.param({"reason": "settled", "ms": 1500, "moved": True}, True, id="the keyboard moved the page"),
    pytest.param({"reason": "settled", "ms": 500, "moved": False}, False, id="the keyboard was up and still"),
    pytest.param(WebDriverException("javascript error: document unloaded"), True, id="the wait failed"),
])
def test_a_keyboard_that_moves_the_page_during_the_wait_drops_the_held_frames(monkeypatch, wait, dropped):
    """So a drag finds its target again on the screen as it is now, not where it was before the keyboard."""
    server = chrome_with_form(**{_ANDROID_KEYBOARD_SETTLE_JS: wait})
    with one_capture_per_source():
        frames = held_frames()
        AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
        assert read_again(frames) is dropped


def test_a_held_view_does_not_wait_for_the_keyboard(monkeypatch):
    """Inside ``holding_view`` the screen must stay as it was when the drag's element was found."""
    server = chrome_with_form()
    with holding_view():
        AppiumWeb(driver=started_driver(monkeypatch, server, ANDROID)).locate("css=#go")
    assert _ANDROID_KEYBOARD_DUE_JS not in [entry[0] for entry in server.log]
    assert steps(server)[:1] == ["measure"]
