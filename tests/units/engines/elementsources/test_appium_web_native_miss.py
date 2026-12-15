import pytest
from appium import webdriver as appium_webdriver

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer

LOGIN_SCREEN = ('<hierarchy rotation="0"><android.widget.Button class="android.widget.Button" text="LOGIN" '
                'content-desc="" resource-id="com.example.app:id/login" bounds="[0,0][400,50]"/></hierarchy>')
NATIVE_APP_ONLY = [{"webviewName": "NATIVE_APP"}]
NO_WEB_CONTENT = "No web content found"


@pytest.fixture
def native_app(monkeypatch):
    """A native Android app, with the WebView source configured beside the native ones."""
    server = AppiumServer(page=LOGIN_SCREEN, answers={"mobile: getContexts": NATIVE_APP_ONLY})
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723",
                                       "capabilities": {"platformName": "Android", "appPackage": "com.example.app"}}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}, {"appium_page_source": {"enabled": True}},
                             {"appium_web": {"enabled": True}}],
    })
    optics.launch_app()
    yield optics
    optics.quit()


@pytest.mark.parametrize("element", ["//*[@name='Sign in']", "id:sign_in"])
def test_a_missed_xpath_on_a_native_screen_says_it_is_not_on_the_screen(native_app, element):
    with pytest.raises(OpticsError) as caught:
        native_app.press_element(element)
    assert caught.value.code == Code.E0201
    assert caught.value.message == f"'{element}' is not on the screen."


def test_a_missed_css_locator_still_says_the_screen_has_no_web_content(native_app):
    with pytest.raises(OpticsError) as caught:
        native_app.press_element("css=#sign_in")
    assert NO_WEB_CONTENT in caught.value.message
