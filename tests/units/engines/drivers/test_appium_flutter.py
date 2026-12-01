"""Flutter widgets through the Optics SDK, on an Appium server whose session runs the Flutter Integration driver."""
import pytest
from appium import webdriver as appium_webdriver

from optics_framework.common.error import Code, OpticsError, explain
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer

FLUTTER = {"platformName": "Android", "automationName": "FlutterIntegration", "appPackage": "com.example.shop"}
NATIVE = {**FLUTTER, "automationName": "UiAutomator2"}

# Widget nodes carry what the Flutter driver matches (key, text, semantics label, widget type); a node with a
# name is also what the accessibility tree shows, as a release build without the Flutter server has it.
APP = (
    "<hierarchy>"
    '<w widget="ElevatedButton" key="pay" text="Pay now" label="Pay" name="Pay now" bounds="[0,0][100,50]"/>'
    '<w widget="ElevatedButton" key="cancel" text="Cancel" label="Cancel order" bounds="[0,60][100,110]"/>'
    '<w widget="TextField" key="email" bounds="[0,120][500,170]"/>'
    '<w widget="Text" key="total" text="Total: 42" bounds="[0,180][300,230]"/>'
    '<w widget="Text" key="terms" text="Terms" bounds="[0,5000][100,5050]"/>'
    '<android.widget.EditText class="android.widget.EditText" bounds="[0,300][500,350]"/>'
    '<android.widget.Button class="android.widget.Button" name="Help" bounds="[0,400][100,450]"/>'
    "</hierarchy>"
)
PAY, CANCEL, EMAIL, HELP = "/hierarchy/w[1]", "/hierarchy/w[2]", "/hierarchy/w[3]", "/hierarchy/android.widget.Button"


@pytest.fixture
def app(monkeypatch, tmp_path):
    started = []

    def start(capabilities):
        server = AppiumServer(page=APP)
        monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
        optics = Optics()
        optics.setup(config={
            "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": capabilities}}],
            "elements_sources": [{"appium_find_element": {"enabled": True}}],
            "execution_output_path": str(tmp_path),
        })
        started.append(optics)
        optics.launch_app()
        return server, optics
    yield start
    for optics in started:
        optics.quit()


def flutter_lookups(server):
    return [entry for entry in server.commands("find_elements") if entry[1].startswith("-flutter")]


@pytest.mark.parametrize(("locator", "pressed"), [
    pytest.param("flutter:key=pay", PAY, id="key"),
    pytest.param("flutter:text=Pay now", PAY, id="text"),
    pytest.param("flutter:text-containing=Cancel", CANCEL, id="text containing"),
    pytest.param("flutter:semantics=Cancel order", CANCEL, id="semantics label"),
    pytest.param("FLUTTER:Type=ElevatedButton", PAY, id="widget type, in any letter case"),
    pytest.param("Help", HELP, id="a native locator in the same session"),
])
def test_press_element_clicks_the_widget_a_locator_names(app, locator, pressed):
    server, optics = app(FLUTTER)
    optics.press_element(locator)
    assert server.commands("clickElement") == [("clickElement", pressed)]


def test_an_index_picks_that_match_of_a_finder(app):
    server, optics = app(FLUTTER)
    optics.press_element("flutter:type=ElevatedButton", index="1")
    assert server.commands("clickElement") == [("clickElement", CANCEL)]


def test_text_keywords_reach_the_widget_and_not_a_native_field_near_it(app):
    server, optics = app(FLUTTER)
    optics.enter_text("flutter:key=email", "ada@example.com")
    optics.clear_element_text("flutter:key=email")
    assert server.commands("sendKeysToElement", "clear") == [("sendKeysToElement", EMAIL, "ada@example.com"), ("clear", EMAIL)]


def test_verifier_keywords_read_widgets(app, fake_time):
    _, optics = app(FLUTTER)
    assert optics.get_text("flutter:key=total") == "Total: 42"
    optics.assert_presence("flutter:key=terms", timeout="1")
    with pytest.raises(OpticsError) as hidden:
        optics.assert_visibility("flutter:key=terms", timeout="1")
    with pytest.raises(OpticsError) as missing:
        optics.assert_presence("flutter:key=refund", timeout="1")
    assert (hidden.value.code, missing.value.code) == (Code.E0201, Code.E0201)


def test_a_native_session_skips_a_flutter_locator_for_the_next_one(app):
    server, optics = app(NATIVE)
    optics.press_element(["flutter:key=pay", "Pay now"])
    assert (server.commands("clickElement"), flutter_lookups(server)) == ([("clickElement", PAY)], [])


def test_a_native_session_says_why_a_flutter_locator_alone_is_not_found(app):
    server, optics = app(NATIVE)
    with pytest.raises(OpticsError) as missed:
        optics.press_element("flutter:key=pay")
    told = explain(missed.value)
    assert (missed.value.code, server.commands("clickElement"), flutter_lookups(server)) == (Code.E0201, [], [])
    assert "automationName FlutterIntegration" in told.summary
    assert "list a text or XPath locator after this one" in told.hint


@pytest.mark.parametrize("locator", ["flutter:id=pay", "flutter:key=", "flutter:pay"])
def test_a_malformed_flutter_locator_is_refused_before_any_lookup(app, locator):
    server, optics = app(FLUTTER)
    with pytest.raises(OpticsError) as refused:
        optics.press_element(locator)
    assert (refused.value.code, flutter_lookups(server)) == (Code.E0205, [])
    assert "flutter:<finder>=<value>" in explain(refused.value).hint
