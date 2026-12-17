"""End-to-end smoke tests for the public ``Optics`` SDK facade."""
import os

import pytest
import yaml
from appium import webdriver as appium_webdriver

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer
from tests.units.fakes import Node, Phone, optics_over, phone_keywords

MOCK_API_YAML_PATH = os.path.join(os.path.dirname(__file__), '../mock_servers/api.yaml')
APPIUM_ONLY = {"driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}], "elements_sources": []}


@pytest.fixture
def optics():
    optics = Optics()
    optics.setup(config=APPIUM_ONLY)
    yield optics
    optics.quit()


def _load_api_yaml_pointed_at(base_url):
    """Load the mock API collection and repoint its base_url at the live server."""
    with open(MOCK_API_YAML_PATH, 'r', encoding='utf-8') as f:
        api_yaml_dict = yaml.safe_load(f)
    api_yaml_dict['api']['collections']['mock']['base_url'] = base_url
    return api_yaml_dict


ANDROID_PHONE = {"platformName": "Android", "appPackage": "com.example.app"}
IOS_PHONE = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "com.example.app"}


@pytest.fixture
def phone(monkeypatch, request):
    """An Optics session on a phone, Android unless the test names other capabilities, that the fake Appium server plays."""
    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    optics = Optics()
    optics.setup(config={"driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723",
                                                        "capabilities": getattr(request, "param", ANDROID_PHONE)}}],
                         "elements_sources": []})
    optics.launch_app()
    yield optics, server
    optics.quit()


@pytest.mark.parametrize("phone", [ANDROID_PHONE, IOS_PHONE], indirect=True, ids=["android", "ios"])
def test_a_test_can_rotate_the_phone_and_leave_the_app_and_come_back(phone):
    optics, server = phone
    optics.rotate_device(" Landscape ")
    optics.send_app_to_background("2.5")
    optics.rotate_device("portrait")
    assert server.commands("set_orientation", "background_app") == [
        ("set_orientation", "landscape"), ("background_app", 2.5), ("set_orientation", "portrait")]


def test_a_test_can_take_the_phone_offline_and_back_online(phone):
    optics, server = phone
    server.answers["mobile: getConnectivity"] = {"wifi": True, "data": True, "airplaneMode": False}
    optics.set_network(" Offline ")
    optics.set_network("ONLINE")
    assert server.commands("mobile: setConnectivity") == [
        ("mobile: setConnectivity", {"wifi": False, "data": False}),
        ("mobile: setConnectivity", {"airplaneMode": False, "wifi": True, "data": True})]


@pytest.mark.parametrize(("keyword", "value"), [
    ("rotate_device", "upside down"),
    ("send_app_to_background", "61"),
    ("set_network", "flaky"),
    ("set_network", "3g"),
    ("set_network", ""),
])
def test_an_interruption_the_keyword_cannot_do_is_refused_before_the_phone_gets_it(phone, keyword, value):
    optics, server = phone
    run = getattr(optics, keyword)
    with pytest.raises(OpticsError) as caught:
        run(value)
    assert caught.value.code == Code.E0403
    assert server.commands("set_orientation", "background_app", "mobile: getConnectivity", "mobile: setConnectivity") == []


def test_api_token_and_otp_flow(mock_api_server, optics):
    # Under "apis", which discovery also accepts, so the facade reads the same spellings as the runner.
    optics.add_api({"apis": _load_api_yaml_pointed_at(mock_api_server)["api"]})
    optics.invoke_api("mock.token")
    optics.add_element("access_token", optics.get_element_value("access_token")[0])
    optics.add_element("userId", optics.get_element_value("userId")[0])
    optics.invoke_api("mock.sendotp")
    assert optics.get_element_value("txnType")[0] == "GEN"


ONE_LABEL = ('<hierarchy rotation="0"><android.widget.TextView class="android.widget.TextView" '
             'text="{}" content-desc="" resource-id="" bounds="[0,0][400,50]"/></hierarchy>')


@pytest.fixture
def account_screen(monkeypatch, request):
    """An Optics session whose Android page source says only "Account Not Found", unless the test names another label."""
    server = AppiumServer(page=ONE_LABEL.format(getattr(request, "param", "Account Not Found")))
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    optics = Optics()
    optics.setup(config={"driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723",
                                                        "capabilities": ANDROID_PHONE}}],
                         "elements_sources": [{"appium_page_source": {"enabled": True}}]})
    optics.launch_app()
    yield optics
    optics.quit()


def test_an_invisible_check_passes_for_a_text_that_is_only_close_to_the_screen(account_screen):
    assert account_screen.is_element("Account Found", "invisible", "0") is None


@pytest.mark.parametrize("text", ["account not found", "Not Found"])
def test_an_invisible_check_fails_for_the_text_or_a_part_of_it(account_screen, text):
    with pytest.raises(OpticsError) as caught:
        account_screen.is_element(text, "invisible", "0")
    assert (caught.value.code, caught.value.message) == (Code.E0401, f"Element '{text}' is visible but expected invisible.")


@pytest.mark.parametrize(("account_screen", "text"), [
    pytest.param("Account Not Found", "Account Not Fund", id="typo"),
    pytest.param("Submit", "Sumbit", id="swapped-letters"),
], indirect=["account_screen"])
def test_a_presence_check_still_finds_a_close_text(account_screen, text):
    assert account_screen.assert_presence(text, "0") is True


@pytest.mark.parametrize(("account_screen", "text"), [
    pytest.param("Lock", "Unlock", id="opposite-prefix"),
    pytest.param("Save", "Saved", id="control-not-the-state-it-sets"),
    pytest.param("Follow", "Following", id="ing-form"),
    pytest.param("Submit", "Submitted", id="doubled-consonant"),
    pytest.param("Saved", "Saving", id="two-forms-of-one-verb"),
], indirect=["account_screen"])
def test_a_presence_check_fails_for_another_form_of_the_word(account_screen, text):
    with pytest.raises(OpticsError) as caught:
        account_screen.assert_presence(text, "0")
    assert (caught.value.code, caught.value.message) == (Code.E0201, f"'{text}' is not on the screen.")


def test_the_library_passes_each_gesture_param_and_tries_each_value_of_a_target(tmp_path):
    phone = Phone([Node("Groceries", (50, 20)), Node("Groceries", (50, 40)), Node("Done", (50, 60)), Node("Done", (50, 80))])
    optics = optics_over(action_keyword=phone_keywords(phone, tmp_path).action_keyword)
    optics.long_press_element("Groceries", duration="2.5", index="1", event_name="held")
    optics.drag_element(["Milk", "Groceries"], ["Archive", "Done"], target_index="1", event_name="moved")
    assert (phone.holds, phone.drags, phone.named) == ([((50, 40), 2.5)], [((50, 20), (50, 80))], ["held", "moved"])


@pytest.mark.parametrize("config, message", [
    pytest.param("elements_sources: []\nelements_sources: []\n",
                 "the config string: 'elements_sources' is written on line 1 and again on line 2", id="YAML"),
    pytest.param('{"driver_sources": [{"appium": {"enabled": true}}], "elements_sources": [], "driver_sources": []}',
                 "the config string: 'driver_sources' is written twice in one object", id="JSON"),
])
def test_setup_refuses_a_config_string_that_writes_a_key_twice(config, message):
    optics = Optics()
    with pytest.raises(OpticsError) as caught:
        optics.setup(config=config)
    assert caught.value.code == Code.E0501
    assert message in caught.value.message
