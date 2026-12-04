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


@pytest.mark.parametrize(("keyword", "value"), [
    ("rotate_device", "upside down"),
    ("send_app_to_background", "-1"),
    ("send_app_to_background", "soon"),
    ("send_app_to_background", "61"),
])
def test_an_interruption_the_keyword_cannot_do_is_refused_before_the_phone_gets_it(phone, keyword, value):
    optics, server = phone
    run = getattr(optics, keyword)
    with pytest.raises(OpticsError) as caught:
        run(value)
    assert caught.value.code == Code.E0403
    assert server.commands("set_orientation", "background_app") == []


def test_api_token_and_otp_flow(mock_api_server, optics):
    optics.add_api(_load_api_yaml_pointed_at(mock_api_server))
    optics.invoke_api("mock.token")
    optics.add_element("access_token", optics.get_element_value("access_token")[0])
    optics.add_element("userId", optics.get_element_value("userId")[0])
    optics.invoke_api("mock.sendotp")
    assert optics.get_element_value("txnType")[0] == "GEN"


ACCOUNT_NOT_FOUND = ('<hierarchy rotation="0"><android.widget.TextView class="android.widget.TextView" '
                     'text="Account Not Found" content-desc="" resource-id="" bounds="[0,0][400,50]"/></hierarchy>')


@pytest.fixture
def account_screen(monkeypatch):
    """An Optics session whose Android page source says only "Account Not Found"."""
    server = AppiumServer(page=ACCOUNT_NOT_FOUND)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    optics = Optics()
    optics.setup(config={"driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723",
                                                        "capabilities": ANDROID_PHONE}}],
                         "elements_sources": [{"appium_page_source": {"enabled": True}}]})
    optics.launch_app()
    yield optics
    optics.quit()


@pytest.mark.parametrize("text", ["Account Found", "Account Not Fund"])
def test_an_invisible_check_passes_for_a_text_that_is_only_close_to_the_screen(account_screen, text):
    assert account_screen.is_element(text, "invisible", "0") is None


@pytest.mark.parametrize("text", ["Account Not Found", "account not found", "Not Found"])
def test_an_invisible_check_fails_for_the_text_or_a_part_of_it(account_screen, text):
    with pytest.raises(OpticsError) as caught:
        account_screen.is_element(text, "invisible", "0")
    assert (caught.value.code, caught.value.message) == (Code.E0401, f"Element '{text}' is visible but expected invisible.")


def test_a_presence_check_still_finds_a_close_text(account_screen):
    account_screen.is_element("Account Not Fund", "visible", "0")
    assert account_screen.assert_presence("Account Found", "0") is True


def test_the_library_passes_each_gesture_param_and_tries_each_value_of_a_target(tmp_path):
    phone = Phone([Node("Groceries", (50, 20)), Node("Groceries", (50, 40)), Node("Done", (50, 60)), Node("Done", (50, 80))])
    optics = optics_over(action_keyword=phone_keywords(phone, tmp_path).action_keyword)
    optics.long_press_element("Groceries", duration="2.5", index="1", event_name="held")
    optics.drag_element(["Milk", "Groceries"], ["Archive", "Done"], target_index="1", event_name="moved")
    assert (phone.holds, phone.drags, phone.named) == ([((50, 40), 2.5)], [((50, 20), (50, 80))], ["held", "moved"])


def test_driverless_optics_runs_api_and_raises_e0104_for_device_keywords(mock_api_server):
    optics = Optics(config={})
    try:
        optics.add_api(_load_api_yaml_pointed_at(mock_api_server))
        optics.invoke_api("mock.token")
        assert optics.get_element_value("access_token")[0]
        assert optics.evaluate("sum_val", "2 + 3") == 5
        optics.sleep("0")

        for call in (
            lambda: optics.launch_app(),
            lambda: optics.get_logs(),
            lambda: optics.press_element("Submit"),
            lambda: optics.swipe_seekbar_to_right_android("Slider"),
            lambda: optics.rotate_device("landscape"),
            lambda: optics.send_app_to_background("1"),
            lambda: optics.get_clipboard_text(),
            lambda: optics.set_clipboard_text("hi"),
            lambda: optics.wait_for_response("/ok"),
            lambda: optics.validate_element("Submit"),
            lambda: optics.capture_screenshot(),
            lambda: optics.capture_pagesource(),
        ):
            with pytest.raises(OpticsError) as caught:
                call()
            assert caught.value.code == Code.E0104
    finally:
        optics.quit()


def test_optics_accepts_empty_yaml_and_rejects_non_mapping_config():
    for empty_cfg in ("", "# comment only\n"):
        empty_optics = Optics()
        try:
            empty_optics.setup(config=empty_cfg)
            assert empty_optics.evaluate("val", "1 + 2") == 3
        finally:
            empty_optics.quit()

    for bad_cfg in ("[1, 2]", "null", "~"):
        bad_optics = Optics()
        with pytest.raises(OpticsError) as caught:
            bad_optics.setup(config=bad_cfg)
        assert caught.value.code == Code.E0503


def test_optics_before_setup_still_raises_value_error():
    optics = Optics()
    with pytest.raises(ValueError, match="Setup not complete"):
        optics.launch_app()
