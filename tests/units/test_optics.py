"""End-to-end smoke tests for the public ``Optics`` SDK facade."""
import importlib.util
import os
from typing import Optional

import pytest
import yaml
from appium import webdriver as appium_webdriver

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics, _install_api_keywords
from tests.units.fake_appium import AppiumServer
from tests.units.fakes import Node, Phone, phone_keywords
from tests.units.popup_helpers import rule, rule_dict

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


FIELDS_BEYOND_THE_SOURCES = {"ai_self_heal": True, "strict_element_match": True, "ocr_while_waiting": False, "halt_duration": 0.5}


def test_setup_from_file_keeps_every_config_key(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("OPTICS_TEST_LOG_DIR", str(tmp_path))
    path.write_text(yaml.safe_dump({
        **APPIUM_ONLY,
        **FIELDS_BEYOND_THE_SOURCES,
        "log_path": "${OPTICS_TEST_LOG_DIR}/internal.log",
        "json_path": "./events.json",
    }), encoding="utf-8")
    optics = Optics()
    optics.setup_from_file(str(path))
    assert {key: getattr(optics.config, key) for key in FIELDS_BEYOND_THE_SOURCES} == FIELDS_BEYOND_THE_SOURCES
    assert os.path.normpath(optics.config.log_path) == str(tmp_path / "internal.log")
    assert optics.config.json_path == str(tmp_path / "events.json")
    optics.quit()


def test_a_second_setup_ends_the_first_session(optics):
    first = optics.session_id
    optics.setup(config=APPIUM_ONLY)
    assert optics.session_id != first
    assert list(optics.session_manager.sessions) == [optics.session_id]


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


def test_date_evaluate_adds_day(optics):
    assert optics.date_evaluate('tomorrow', '2025-08-14', '+1 day') == '15 August'


def test_setup_with_a_popup_rule_that_cannot_work():
    optics, config = Optics(), {**APPIUM_ONLY, "popup_rules": [rule_dict(action={"type": "swipe", "target": "x"})]}
    with pytest.raises(OpticsError) as caught:
        optics.setup(config=config)
    assert (caught.value.code, caught.value.message) == (
        Code.E0501, "popup_rules['Rate Us'].action.type: Input should be 'tap', 'back', 'alert', 'module' or 'none' (got 'swipe')")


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


class TestAddPopupRules:
    def test_add_popup_rules(self, optics):
        optics.add_popup_rules([rule_dict("A")])
        optics.add_popup_rules([rule_dict("B", max_per_step=5), rule("A", max_per_step=1)])
        assert optics.session_manager.sessions[optics.session_id].config.popup_rules == [
            rule("A", max_per_step=1), rule("B", max_per_step=5)]

    def test_add_popup_rules_that_cannot_work(self, optics):
        rules = [rule_dict(action={"type": "tap"})]
        with pytest.raises(OpticsError) as caught:
            optics.add_popup_rules(rules)
        assert (caught.value.code, caught.value.message) == (
            Code.E0501, "add_popup_rules: popup_rules['Rate Us'].action: action 'tap' needs a target")

    def test_add_popup_rules_before_setup(self):
        optics, rules = Optics(), [rule_dict()]
        with pytest.raises(OpticsError) as caught:
            optics.add_popup_rules(rules)
        assert (caught.value.code, caught.value.message) == (Code.E0101, "Setup not complete. Call setup() first.")


def test_the_library_passes_each_gesture_param_and_tries_each_value_of_a_target(tmp_path):
    phone = Phone([Node("Groceries", (50, 20)), Node("Groceries", (50, 40)), Node("Done", (50, 60)), Node("Done", (50, 80))])
    optics = Optics()
    optics.action_keyword = phone_keywords(phone, tmp_path).action_keyword
    optics.long_press_element("Groceries", duration="2.5", index="1", event_name="held")
    optics.drag_element(["Milk", "Groceries"], ["Archive", "Done"], target_index="1", event_name="moved")
    assert (phone.holds, phone.drags, phone.named) == ([((50, 40), 2.5)], [((50, 20), (50, 80))], ["held", "moved"])


def test_generated_wrappers_preserve_adapters_varargs_and_fallback(phone, optics, tmp_path):
    optics_phone, server = phone
    optics_phone.send_app_to_background(2.5)
    assert server.commands("background_app") == [("background_app", 2.5)]

    target = Phone([Node("Groceries", (50, 20))])
    local = Optics()
    kw = phone_keywords(target, tmp_path)
    local.action_keyword = kw.action_keyword
    local.verifier = kw.verifier

    local.press_element("Groceries", aoi_x=None, aoi_y="", aoi_width="none", aoi_height=None)
    local.press_checkbox(["Missing", "Groceries"])
    local.is_element("Groceries", "visible", "1")
    assert target.taps == [(50, 20), (50, 20)]

    optics.add_module("Inc", [("Evaluate", ["total", "1 + 1"])])
    assert optics.run_loop("Inc", "2") == [[2], [2]]
    assert optics.condition("1 == 1", "Inc") == [2]


def test_new_api_keyword_is_auto_exposed_with_robot_name_and_fallback():
    class ActionKeyword:
        def custom_tap(self, element: str, retries: str = "1", event_name: Optional[str] = None) -> str:
            """Tap with custom retries."""
            if element == "missing":
                raise OpticsError(Code.E0201, message="not found")
            return f"{element}:{retries}:{event_name}"

    class DynamicOptics(Optics):
        pass

    _install_api_keywords(DynamicOptics, (ActionKeyword,))
    if importlib.util.find_spec("robot") is not None:
        assert getattr(DynamicOptics.custom_tap, "robot_name", None) == "Custom Tap"
    facade = DynamicOptics()
    facade.action_keyword = ActionKeyword()
    assert facade.custom_tap(["missing", "submit"], retries="2") == "submit:2:None"
