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


NEAR_LABEL_PAGE = (
    '<hierarchy rotation="0">'
    '<android.view.View class="android.view.View" text="" content-desc="Payment successfull" bounds="[0,0][400,50]"/>'
    '<android.widget.Button class="android.widget.Button" text="Back to home page" content-desc="" bounds="[0,100][400,150]"/>'
    "</hierarchy>"
)
NEAR_LABEL_XPATH = '//android.view.View[@content-desc="Payment successful"]'
TEXT_INSIDE_A_LABEL = "Back to home"


@pytest.mark.parametrize("config, xpath_loosens", [
    ({}, True),
    ({"strict_xpath_match": True}, False),
    ({"strict": True}, False),
])
def test_strict_xpath_match_stops_only_xpath_loosening(source, config, xpath_loosens):
    src = source(page=NEAR_LABEL_PAGE, **config)
    assert src.check_elements([NEAR_LABEL_XPATH]) == [xpath_loosens]
    if not xpath_loosens:
        with pytest.raises(ElementNotFound):
            src.locate(NEAR_LABEL_XPATH)
    text_stays_loose = not config.get("strict")
    assert src.check_elements([TEXT_INSIDE_A_LABEL]) == [text_stays_loose]
