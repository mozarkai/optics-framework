from types import SimpleNamespace

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers import appium as appium_driver_module
from tests.units.fake_appium import AppiumServer, started_driver

BANK = "com.bank.app"
BANK_WEBVIEW = f"WEBVIEW_{BANK}"
OTP_SCREEN = "<hierarchy><android.webkit.WebView class='android.webkit.WebView' bounds='[0,210][1080,2340]'/></hierarchy>"
NATIVE_SCREEN = "<hierarchy><android.widget.Button class='android.widget.Button' text='LOGIN'/></hierarchy>"
PROBE_BOX_AND_VIEWPORT = [0, 0, 100, 40, [0, 0, 1000, 2000]]
PROBE_LABEL = "optics-probe-otp"
OTP_SCREEN_WITH_PROBE = OTP_SCREEN.replace(
    "/></hierarchy>", f"><android.view.View content-desc='{PROBE_LABEL}' bounds='[100,410][200,450]'/>"
                      "</android.webkit.WebView></hierarchy>")
CHROME = "com.android.chrome"
CHROME_WEBVIEW = "WEBVIEW_chrome"
BUTTON = {"x": 0, "y": 0, "width": 100, "height": 40}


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


def _removes_the_probe(server):
    return any(entry[0] == "page script" and appium_driver_module._PROBE_REMOVE_JS in entry for entry in server.log)


def _place_a_button_as_the_screen_changes(monkeypatch, server, driver, screen_during_read):
    monkeypatch.setattr(appium_driver_module, "_PROBE_TIMEOUT_S", 0)
    monkeypatch.setattr(appium_driver_module, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="otp")))
    with driver.web_context():
        server.log.clear()
        server.page = screen_during_read
        return driver.web_rects_to_screen([BUTTON])[0]


def test_placing_a_web_element_while_its_web_view_is_on_screen_returns_to_the_page(monkeypatch):
    server, driver = _bank_on_its_otp_page(monkeypatch, [{"url": "https://bank.test/otp"}])

    placed = _place_a_button_as_the_screen_changes(monkeypatch, server, driver, OTP_SCREEN_WITH_PROBE)

    assert {key: placed[key] for key in BUTTON} == {"x": 100, "y": 410, "width": 100, "height": 40}
    assert ("context", BANK_WEBVIEW) in server.log
    assert _removes_the_probe(server)


def test_placing_a_web_element_whose_web_view_closed_mid_read_stays_out_of_the_page(monkeypatch):
    server, driver = _bank_on_its_otp_page(monkeypatch, [{"url": "https://bank.test/otp"}])

    with pytest.raises(OpticsError) as caught:
        _place_a_button_as_the_screen_changes(monkeypatch, server, driver, NATIVE_SCREEN)

    assert caught.value.code == Code.E0201
    assert caught.value.message == "The web page left the screen while it was being read."
    assert ("context", BANK_WEBVIEW) not in server.log
    assert not _removes_the_probe(server)


def test_a_chrome_page_android_does_not_list_is_not_taken_for_a_closed_one(monkeypatch):
    server = AppiumServer(
        answers={"mobile: getContexts": lambda *_: [{"webviewName": CHROME_WEBVIEW, "info": {"Android-Package": CHROME},
                                                     "pages": [{"url": "https://shop.test/"}]}],
                 "window_handles": ["tab-1"], "current_window_handle": "tab-1", "current_context": CHROME_WEBVIEW,
                 "page script": lambda *_: PROBE_BOX_AND_VIEWPORT},
        page=NATIVE_SCREEN,
    )
    driver = started_driver(monkeypatch, server, {"platformName": "Android", "appium:automationName": "UiAutomator2",
                                                  "appium:appPackage": CHROME})
    driver._page_unlisted = True
    monkeypatch.setattr(driver, "_unlisted_viewport", lambda *_: [])

    with pytest.raises(OpticsError) as caught:
        _place_a_button_as_the_screen_changes(monkeypatch, server, driver, NATIVE_SCREEN)

    assert caught.value.message == "Cannot place the web element: the page is not in the screen's accessibility tree."
    assert ("context", CHROME_WEBVIEW) in server.log
    assert _removes_the_probe(server)
