"""End-to-end smoke tests for the public ``Optics`` SDK facade."""
import inspect
import os
from unittest.mock import MagicMock

import pytest
import yaml

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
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


FIELDS_BEYOND_THE_SOURCES = {"ai_self_heal": True, "strict_element_match": True, "halt_duration": 0.5}


def test_setup_from_file_keeps_every_config_key(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**APPIUM_ONLY, **FIELDS_BEYOND_THE_SOURCES}), encoding="utf-8")
    optics = Optics()
    optics.setup_from_file(str(path))
    assert {key: getattr(optics.config, key) for key in FIELDS_BEYOND_THE_SOURCES} == FIELDS_BEYOND_THE_SOURCES
    optics.quit()


def test_a_second_setup_ends_the_first_session(optics):
    first = optics.session_id
    optics.setup(config=APPIUM_ONLY)
    assert optics.session_id != first
    assert list(optics.session_manager.sessions) == [optics.session_id]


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


class TestNetworkSdkExposure:
    """The public SDK exposes the network operations and forwards every argument to the layer below."""

    @pytest.fixture
    def sdk(self):
        """A bare Optics whose ActionKeyword and Verifier are doubles that record how the SDK called them."""
        optics = Optics()
        optics.action_keyword = MagicMock(spec=ActionKeyword)
        optics.verifier = MagicMock(spec=Verifier)
        return optics

    def test_the_five_network_operations_are_public(self):
        exposed = {"start_network_capture", "stop_network_capture", "get_network_responses",
                   "wait_for_network_response", "assert_network_response"}
        assert exposed <= set(dir(Optics))

    def test_start_and_stop_network_capture_delegate(self, sdk):
        assert sdk.start_network_capture() is None
        assert sdk.stop_network_capture() is None
        sdk.action_keyword.start_network_capture.assert_called_once_with()
        sdk.action_keyword.stop_network_capture.assert_called_once_with()

    def test_get_network_responses_forwards_the_pattern(self, sdk):
        sdk.action_keyword.get_network_responses.return_value = [{"url": "https://api.test/x"}]

        assert sdk.get_network_responses("orders") == [{"url": "https://api.test/x"}]
        sdk.action_keyword.get_network_responses.assert_called_once_with(url_pattern="orders")

    def test_get_network_responses_keeps_its_defaults(self, sdk):
        sdk.get_network_responses()
        sdk.action_keyword.get_network_responses.assert_called_once_with(url_pattern=None)

    def test_wait_for_network_response_forwards_the_timeout(self, sdk):
        sdk.action_keyword.wait_for_network_response.return_value = {"url": "https://api.test/x"}

        assert sdk.wait_for_network_response("orders", timeout="5") == {"url": "https://api.test/x"}
        sdk.action_keyword.wait_for_network_response.assert_called_once_with(
            url_pattern="orders", timeout="5", wait_for_body=True)

    def test_wait_for_network_response_defaults_to_thirty_seconds(self, sdk):
        sdk.wait_for_network_response("orders")
        sdk.action_keyword.wait_for_network_response.assert_called_once_with(
            url_pattern="orders", timeout="30", wait_for_body=True)

    def test_wait_for_network_response_can_skip_waiting_for_the_body(self, sdk):
        sdk.action_keyword.wait_for_network_response.return_value = {"url": "https://api.test/x"}

        assert sdk.wait_for_network_response("orders", wait_for_body=False) == {"url": "https://api.test/x"}
        sdk.action_keyword.wait_for_network_response.assert_called_once_with(
            url_pattern="orders", timeout="30", wait_for_body=False)

    def test_assert_network_response_forwards_every_check_and_event_name(self, sdk):
        sdk.verifier.assert_network_response.return_value = True

        assert sdk.assert_network_response("orders", status="200", json_path="a.b", expected="42",
                                           timeout="5", event_name="checked") is True
        sdk.verifier.assert_network_response.assert_called_once_with(
            url_pattern="orders", status="200", json_path="a.b", expected="42",
            timeout="5", event_name="checked")

    def test_assert_network_response_keeps_its_defaults(self, sdk):
        sdk.assert_network_response("orders", status="200")
        sdk.verifier.assert_network_response.assert_called_once_with(
            url_pattern="orders", status="200", json_path=None, expected=None,
            timeout="30", event_name=None)

    def test_an_existing_sdk_wrapper_still_delegates(self, sdk):
        sdk.action_keyword.get_dialog_message.return_value = "hello"

        assert sdk.get_dialog_message() == "hello"
        sdk.action_keyword.get_dialog_message.assert_called_once_with()

    def test_the_public_signatures_keep_their_defaults(self):
        expected = {
            "get_network_responses": [("url_pattern", None)],
            "wait_for_network_response": [
                ("url_pattern", inspect.Parameter.empty), ("timeout", "30"), ("wait_for_body", True)],
            "assert_network_response": [
                ("url_pattern", inspect.Parameter.empty), ("status", None), ("json_path", None), ("expected", None),
                ("timeout", "30"), ("event_name", None)],
        }
        for name, params in expected.items():
            signature = inspect.signature(getattr(Optics, name))
            assert [(p.name, p.default) for p in signature.parameters.values() if p.name != "self"] == params

    def test_network_operations_before_setup_fail(self):
        optics = Optics()
        for call in (
            lambda: optics.start_network_capture(),
            lambda: optics.stop_network_capture(),
            lambda: optics.get_network_responses(),
            lambda: optics.wait_for_network_response("orders"),
            lambda: optics.assert_network_response("orders", status="200"),
        ):
            with pytest.raises(ValueError, match="Setup not complete"):
                call()
