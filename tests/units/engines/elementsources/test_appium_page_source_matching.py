"""How the Appium page source matches a name on an Android screen, strict and loose."""
import pytest

from optics_framework.engines.elementsources import appium_page_source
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

    def on_screen(strict=False, page=PAGE, capabilities=ANDROID):
        driver = appium_driver(monkeypatch, AppiumServer(page=page), capabilities, strict_element_match=strict)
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


@pytest.mark.parametrize(("label", "wanted", "found"), [
    pytest.param("Sign in with email", "Sign in", True, id="the first words of a label"),
    pytest.param("Total: $5.99", "Total: $5", False, id="a price cut at its decimal mark"),
    pytest.param("Price $1,299", "Price $1", False, id="a price cut at its group mark"),
    pytest.param("Version 2.10.3", "Version 2.10", False, id="a version cut at a dot"),
])
def test_a_loose_check_finds_a_phrase_in_a_label_only_as_its_whole_words(source, label, wanted, found):
    page = ('<hierarchy rotation="0"><android.widget.TextView class="android.widget.TextView" '
            f'text="{label}" content-desc="" resource-id="" bounds="[0,0][400,50]"/></hierarchy>')
    assert source(page=page).check_elements([wanted]) == [found]
