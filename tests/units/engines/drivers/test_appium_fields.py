import pytest

from appium.webdriver.common.appiumby import AppiumBy

from tests.units.fake_appium import AppiumServer, appium_driver

ANDROID = (
    '<hierarchy rotation="0">'
    '<android.widget.LinearLayout class="android.widget.LinearLayout" bounds="[0,0][1000,400]">'
    '<android.view.View class="android.view.View" bounds="[0,0][1000,200]">'
    '<android.widget.TextView class="android.widget.TextView" text="First Name" bounds="[0,0][300,50]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[0,60][1000,150]"/>'
    "</android.view.View>"
    '<android.view.View class="android.view.View" bounds="[0,200][1000,400]">'
    '<android.widget.TextView class="android.widget.TextView" text="Last Name" bounds="[0,200][300,250]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[0,260][1000,350]"/>'
    "</android.view.View>"
    "</android.widget.LinearLayout>"
    '<android.view.View class="android.view.View" bounds="[0,450][1000,600]">'
    '<android.view.View class="android.view.View" bounds="[0,450][500,500]">'
    '<android.widget.TextView class="android.widget.TextView" text="Enter Mobile Number" bounds="[0,450][500,500]"/>'
    "</android.view.View>"
    '<android.widget.EditText class="android.widget.EditText" hint="Mobile Number" bounds="[0,510][1000,600]"/>'
    "</android.view.View>"
    "</hierarchy>"
)


BESIDE = (
    '<hierarchy rotation="0">'
    '<android.view.View class="android.view.View" bounds="[0,0][1000,200]">'
    '<android.widget.TextView class="android.widget.TextView" text="Enter password:" bounds="[0,0][200,50]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[220,0][1000,50]"/>'
    '<android.widget.TextView class="android.widget.TextView" text="Confirm password:" bounds="[0,60][200,110]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[220,60][1000,110]"/>'
    "</android.view.View>"
    "</hierarchy>"
)


UNDER = (
    '<hierarchy rotation="0">'
    '<android.view.View class="android.view.View" bounds="[0,0][1000,300]">'
    '<android.widget.TextView class="android.widget.TextView" text="Name on card" bounds="[0,0][300,50]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[0,60][1000,140]"/>'
    '<android.widget.TextView class="android.widget.TextView" text="Card number" bounds="[0,150][300,200]"/>'
    '<android.widget.EditText class="android.widget.EditText" text="" bounds="[0,210][1000,290]"/>'
    "</android.view.View>"
    "</hierarchy>"
)


@pytest.mark.parametrize("page, caption, field", [
    (ANDROID, "Last Name", "[0,260][1000,350]"),
    (BESIDE, "Confirm password:", "[220,60][1000,110]"),
    (UNDER, "Card number", "[0,210][1000,290]"),
])
def test_enter_text_on_a_caption_types_into_its_field(monkeypatch, page, caption, field):
    server = AppiumServer(page=page)
    driver = appium_driver(monkeypatch, server, {"platformName": "Android", "appium:automationName": "UiAutomator2",
                                                 "appium:appPackage": "in.app"})
    driver.start_session()
    driver.enter_text_element(server.nodes(AppiumBy.XPATH, f"//*[@text='{caption}']")[0], "Doe")
    assert server.commands("send_keys") == [("send_keys", field, "Doe")]
