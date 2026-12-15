import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers import appium as appium_driver_module
from tests.units.fake_appium import AppiumServer, started_driver

BANK = "com.bank.app"
BANK_WEBVIEW = f"WEBVIEW_{BANK}"
OTP_SCREEN = "<hierarchy><android.webkit.WebView class='android.webkit.WebView' bounds='[0,210][1080,2340]'/></hierarchy>"
NATIVE_SCREEN = "<hierarchy><android.widget.Button class='android.widget.Button' text='LOGIN'/></hierarchy>"
PROBE_BOX_AND_VIEWPORT = [0, 0, 100, 40, [0, 0, 1000, 2000]]


def _bank_on_its_otp_page(monkeypatch, pages):
    server = AppiumServer(
        answers={"mobile: getContexts": lambda *_: [{"webviewName": BANK_WEBVIEW, "pages": pages}],
                 "window_handles": ["tab-1"], "current_window_handle": "tab-1", "current_context": BANK_WEBVIEW,
                 "page script": lambda *_: PROBE_BOX_AND_VIEWPORT},
        page=OTP_SCREEN,
    )
    driver = started_driver(monkeypatch, server, {"platformName": "Android", "appium:automationName": "UiAutomator2",
                                                  "appium:appPackage": BANK})
    with driver.web_context():
        pass
    server.log.clear()
    return server, driver


@pytest.mark.parametrize(("screen_now", "enters_the_page"), [
    pytest.param(OTP_SCREEN, True, id="WebView still on screen"),
    pytest.param(NATIVE_SCREEN, False, id="back on a native screen"),
])
def test_a_web_lookup_enters_a_known_web_context_only_while_a_web_view_is_on_screen(
        monkeypatch, screen_now, enters_the_page):
    pages = [{"url": "https://bank.test/otp"}]
    server, driver = _bank_on_its_otp_page(monkeypatch, pages)
    server.page = screen_now
    if not enters_the_page:
        pages.clear()

    if enters_the_page:
        with driver.web_context():
            pass
    else:
        with pytest.raises(OpticsError) as caught, driver.web_context():
            pass
        assert caught.value.code == Code.E0201
    assert (("context", BANK_WEBVIEW) in server.log) is enters_the_page


@pytest.mark.parametrize(("screen_during_read", "returns_to_the_page"), [
    pytest.param(OTP_SCREEN, True, id="WebView still on screen"),
    pytest.param(NATIVE_SCREEN, False, id="WebView closed mid-read"),
])
def test_placing_a_web_element_returns_to_its_page_only_while_a_web_view_is_on_screen(
        monkeypatch, screen_during_read, returns_to_the_page):
    monkeypatch.setattr(appium_driver_module, "_PROBE_TIMEOUT_S", 0)
    server, driver = _bank_on_its_otp_page(monkeypatch, [{"url": "https://bank.test/otp"}])

    def place_a_button_as_the_screen_changes():
        with driver.web_context():
            server.log.clear()
            server.page = screen_during_read
            driver.web_rects_to_screen([{"x": 0, "y": 0, "width": 100, "height": 40}])

    with pytest.raises(OpticsError) as caught:
        place_a_button_as_the_screen_changes()

    assert caught.value.code == Code.E0201
    assert (("context", BANK_WEBVIEW) in server.log) is returns_to_the_page
