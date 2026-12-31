"""How the Appium page source matches a name on an Android screen, strict and loose."""
import pytest

from optics_framework.engines.elementsources import appium_page_source
from optics_framework.common.error import ElementNotFound
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from tests.units.fake_appium import AppiumServer, appium_driver
from tests.units.fakes import FakeTime

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
PAGE = "".join([
    '<hierarchy rotation="0">',
    *(f'<{cls} class="{cls}" text="{text}" content-desc="" resource-id="{rid}" bounds="{bounds}"/>' for cls, text, rid, bounds in [
        ("android.widget.RadioButton", "Buy 101 devices", "com.app:id/buy_101", "[0,0][200,50]"),
        ("android.widget.Button", "Add", "", "[0,100][100,150]"),
        ("android.widget.Button", "Add", "", "[0,200][100,250]"),
    ]),
    "</hierarchy>",
])


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(appium_page_source, "time", FakeTime())

    def on_screen(strict=False, page=PAGE, capabilities=ANDROID, **config):
        driver = appium_driver(monkeypatch, AppiumServer(page=page), capabilities, strict_element_match=strict, **config)
        driver.start_session()
        return AppiumPageSource(driver=driver)
    return on_screen


@pytest.mark.parametrize("strict", [False, True])
def test_a_text_locator_finds_android_field_by_hint(source, strict):
    hint_page = (
        '<hierarchy rotation="0">'
        '<android.widget.EditText class="android.widget.EditText" text="" content-desc="" '
        'hint="Email address" clickable="true" bounds="[10,20][500,100]"/>'
        "</hierarchy>"
    )
    src = source(strict=strict, page=hint_page)
    assert src.locate("Email address").rect == {"x": 10, "y": 20, "width": 490, "height": 80}
    assert src.check_elements(["Email address"]) == [True]


def test_a_text_locator_finds_android_field_by_padded_hint(source):
    padded_page = (
        '<hierarchy rotation="0">'
        '<android.widget.EditText class="android.widget.EditText" text="" content-desc="" '
        'hint=" Email address " clickable="true" bounds="[10,20][500,100]"/>'
        "</hierarchy>"
    )
    src = source(strict=True, page=padded_page)
    assert src.locate("Email address").rect == {"x": 10, "y": 20, "width": 490, "height": 80}


def test_an_index_picks_the_nth_match_across_padded_and_unpadded_hints(source):
    mixed_page = (
        '<hierarchy rotation="0">'
        '<android.widget.EditText class="android.widget.EditText" text="" content-desc="" '
        'hint="Email address" clickable="true" bounds="[10,20][500,100]"/>'
        '<android.widget.EditText class="android.widget.EditText" text="" content-desc="" '
        'hint=" Email address " clickable="true" bounds="[10,120][500,200]"/>'
        "</hierarchy>"
    )
    src = source(strict=True, page=mixed_page)
    assert src.locate("Email address", index=1).rect == {"x": 10, "y": 120, "width": 490, "height": 80}


def button(label, resource_id=""):
    return (f'<hierarchy rotation="0"><android.widget.Button class="android.widget.Button" text="{label}" content-desc="" '
            f'resource-id="{resource_id}" bounds="[0,0][400,50]"/></hierarchy>')


@pytest.mark.parametrize("config", [{}, {"strict_xpath_match": True}, {"strict": True}], ids=["default", "strict-xpath", "strict"])
@pytest.mark.parametrize(("shown", "xpath"), [
    pytest.param(button("Failed", "in.app:id/status"), '//*[@resource-id="in.app:id/status"][@text="Success"]', id="shared-id"),
    pytest.param(button("Delete", "in.app:id/row"), '//*[@resource-id="in.app:id/row" and @text="Keep"]', id="shared-id-and"),
    pytest.param(button("Help", "in.app:id/login_help"), '//*[@resource-id="in.app:id/login"]', id="longer-id"),
    pytest.param(button("Resend OTP after 00:67s"), '//*[@text="Resend OTP"]', id="longer-label"),
    pytest.param(button("Paused"), '//*[@text="Passed"]', id="close-spelling"),
    pytest.param(button("Paused"), 'xpath=count(//*[@text="Passed"])', id="a-number"),
])
def test_an_xpath_never_finds_another_element(source, config, shown, xpath):
    src = source(page=shown, **config)
    assert src.check_elements([xpath]) == [False]
    with pytest.raises(ElementNotFound):
        src.locate(xpath)


@pytest.mark.parametrize(("config", "found"), [({}, True), ({"strict_xpath_match": True}, False), ({"strict": True}, False)])
@pytest.mark.parametrize(("shown", "xpath"), [
    pytest.param(button("Sign in."), '//android.widget.Button[@text="Sign In"]', id="label"),
    pytest.param(button("Pay", "in.app.debug:id/pay"), '//*[@resource-id="in.app:id/pay"]', id="id-in-another-build"),
])
def test_an_xpath_finds_the_same_element_written_differently_unless_strict(source, config, found, shown, xpath):
    assert source(page=shown, **config).check_elements([xpath]) == [found]


@pytest.mark.parametrize(("config", "found"), [({}, True), ({"strict_xpath_match": True}, True), ({"strict": True}, False)])
def test_a_text_locator_finds_its_words_in_a_longer_label_unless_strict(source, config, found):
    assert source(page=button("Back to home page"), **config).check_elements(["Back to home"]) == [found]


@pytest.mark.parametrize(("shown", "text"), [("Light mode", "Night mode"), ("Save", "Saved"), ("Order skipped", "Order shipped")])
def test_a_text_locator_never_finds_a_label_spelled_close_to_it(source, shown, text):
    src = source(page=button(shown))
    assert src.check_elements([text]) == [False]
    with pytest.raises((ElementNotFound, RuntimeError)):
        src.locate(text)


@pytest.mark.parametrize(("bounds", "displayed", "shown"), [
    pytest.param("[0,0][200,50]", "true", True, id="on the screen"),
    pytest.param("[0,3000][200,3050]", "true", False, id="scrolled below the screen"),
    pytest.param("[0,0][200,50]", "false", False, id="hidden"),
])
def test_a_text_is_visible_only_where_the_user_sees_it(source, bounds, displayed, shown):
    page = f'<hierarchy><t class="t" text="Total" content-desc="" resource-id="" bounds="{bounds}" displayed="{displayed}"/></hierarchy>'
    assert source(strict=True, page=page).check_elements(["Total", "Not there"], visible=True) == [shown, False]
