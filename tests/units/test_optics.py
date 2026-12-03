"""End-to-end smoke tests for the public ``Optics`` SDK facade."""
import os
from types import SimpleNamespace

import pytest
import yaml

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import ErrorDefinitions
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


class TestAddErrorDefinitions:
    def test_merges_dicts_overwrites_existing_code_and_defaults_metadata(self, optics, monkeypatch):
        optics.add_error_definitions({
            "ERR_AUTH": {"match_string": "old banner", "description": "Old", "severity": "low"},
        })
        optics.add_error_definitions({
            "ERR_CRASH": {"match_string": "App crashed"},
        })

        _set_page_source(optics, monkeypatch, lambda: ("<html><body>old banner and App crashed</body></html>", "ts"))
        assert optics.capture_and_detect() == [
            {
                "error_code": "ERR_AUTH",
                "matched_on": "match_string",
                "match_string": "old banner",
                "description": "Old",
                "severity": "low",
                "detected_at": "end_of_run",
            },
            {
                "error_code": "ERR_CRASH",
                "matched_on": "match_string",
                "match_string": "App crashed",
                "description": "",
                "severity": "",
                "detected_at": "end_of_run",
            },
        ]

        optics.add_error_definitions({
            "ERR_AUTH": {"match_string": "new banner", "description": "Updated", "severity": "high"},
        })

        _set_page_source(optics, monkeypatch, lambda: ("<html><body>old banner</body></html>", "ts"))
        assert optics.capture_and_detect() == []

        _set_page_source(optics, monkeypatch, lambda: ("<html><body>new banner and App crashed</body></html>", "ts"))
        assert optics.capture_and_detect() == [
            {
                "error_code": "ERR_AUTH",
                "matched_on": "match_string",
                "match_string": "new banner",
                "description": "Updated",
                "severity": "high",
                "detected_at": "end_of_run",
            },
            {
                "error_code": "ERR_CRASH",
                "matched_on": "match_string",
                "match_string": "App crashed",
                "description": "",
                "severity": "",
                "detected_at": "end_of_run",
            },
        ]

    def test_accepts_error_definitions_model(self, optics, monkeypatch):
        defs = ErrorDefinitions()
        defs.add_error("E1", match_string="Session expired", description="Auth lost", severity="high")
        defs.add_error("E2", match_string="Network error")

        optics.add_error_definitions(defs)
        _set_page_source(optics, monkeypatch, lambda: ("<html><body>Session expired and Network error</body></html>", "ts"))

        assert optics.capture_and_detect() == [
            {
                "error_code": "E1",
                "matched_on": "match_string",
                "match_string": "Session expired",
                "description": "Auth lost",
                "severity": "high",
                "detected_at": "end_of_run",
            },
            {
                "error_code": "E2",
                "matched_on": "match_string",
                "match_string": "Network error",
                "description": "",
                "severity": "",
                "detected_at": "end_of_run",
            },
        ]

    @pytest.mark.parametrize("bad_source", [["ERR"], "ERR", 123])
    def test_rejects_unsupported_input_types(self, optics, bad_source):
        with pytest.raises(TypeError, match="source must be a dict or ErrorDefinitions instance"):
            optics.add_error_definitions(bad_source)

    @pytest.mark.parametrize("after_quit", [False, True], ids=["before setup", "after quit"])
    def test_requires_active_session(self, optics, after_quit):
        if after_quit:
            optics.quit()
            target = optics
        else:
            target = Optics()

        with pytest.raises(OpticsError) as caught:
            target.add_error_definitions({"E1": {"match_string": "Crash"}})
        assert (caught.value.code, caught.value.message) == (Code.E0101, "Setup not complete. Call setup() first.")


def _set_page_source(optics, monkeypatch, get_page_source):
    session = optics.session_manager.sessions[optics.session_id]
    source = SimpleNamespace(get_page_source=get_page_source)
    monkeypatch.setattr(session.optics, "get_element_source", lambda: InstanceFallback([source]))


def _raise_page_source_error():
    raise RuntimeError("source offline")


class TestCaptureAndDetect:
    @pytest.mark.parametrize("after_quit", [False, True], ids=["before setup", "after quit"])
    def test_returns_empty_without_active_session(self, optics, after_quit):
        if after_quit:
            optics.quit()
            target = optics
        else:
            target = Optics()

        assert target.capture_and_detect() == []

    @pytest.mark.parametrize(
        ("definitions", "reader"),
        [
            pytest.param(None, lambda: ("<html><body>App crashed</body></html>", "ts"), id="none definitions"),
            pytest.param(ErrorDefinitions(), lambda: ("<html><body>App crashed</body></html>", "ts"), id="empty definitions"),
            pytest.param(
                {"E1": {"match_string": "App crashed"}},
                _raise_page_source_error,
                id="capture raises",
            ),
        ],
    )
    def test_returns_empty_when_definitions_missing_or_capture_fails(self, optics, monkeypatch, definitions, reader):
        if definitions is not None:
            optics.add_error_definitions(definitions)
        _set_page_source(optics, monkeypatch, reader)

        assert optics.capture_and_detect() == []

    @pytest.mark.parametrize(
        ("page_source", "expected"),
        [
            pytest.param(
                '<!DOCTYPE html><html><body><div class="noise-attr"></div><p>Session expired</p></body></html>',
                [{
                    "error_code": "ERR_BANNER",
                    "matched_on": "match_string",
                    "match_string": "Session Expired",
                    "description": "Auth lost",
                    "severity": "high",
                    "detected_at": "end_of_run",
                }],
                id="visible html",
            ),
            pytest.param(
                '<hierarchy><node resource-id="noise-attr" bounds="[0,0][10,10]" content-desc="Session Expired"/></hierarchy>',
                [{
                    "error_code": "ERR_BANNER",
                    "matched_on": "match_string",
                    "match_string": "Session Expired",
                    "description": "Auth lost",
                    "severity": "high",
                    "detected_at": "end_of_run",
                }],
                id="mobile xml content-desc",
            ),
            pytest.param(
                '<hierarchy><node data-text="noise-attr" aria-label="noise-attr" label="Session Expired"',
                [{
                    "error_code": "ERR_BANNER",
                    "matched_on": "match_string",
                    "match_string": "Session Expired",
                    "description": "Auth lost",
                    "severity": "high",
                    "detected_at": "end_of_run",
                }],
                id="malformed xml fallback",
            ),
            pytest.param("<html><body><p>Welcome home</p></body></html>", [], id="clean screen"),
        ],
    )
    def test_detects_visible_errors_across_page_sources(self, optics, monkeypatch, page_source, expected):
        defs = ErrorDefinitions()
        defs.add_error("ERR_NOISE", match_string="noise-attr")
        defs.add_error("ERR_BANNER", match_string="Session Expired", description="Auth lost", severity="high")
        optics.add_error_definitions(defs)
        _set_page_source(optics, monkeypatch, lambda: (page_source, "ts"))

        assert optics.capture_and_detect() == expected

    @pytest.mark.parametrize(
        ("page_source", "expected"),
        [
            pytest.param(
                '<hierarchy><node text="Notice [e.1] and err_code_only"/></hierarchy>',
                [
                    {
                        "error_code": "ERR_REGEX",
                        "matched_on": "match_string",
                        "match_string": "[E.1]",
                        "description": "Literal brackets",
                        "severity": "medium",
                        "detected_at": "after_checkout",
                        "test_case": "TC_Pay",
                    },
                    {
                        "error_code": "ERR_CODE_ONLY",
                        "matched_on": "code",
                        "match_string": "never-shown",
                        "description": "Code fallback",
                        "severity": "low",
                        "detected_at": "after_checkout",
                        "test_case": "TC_Pay",
                    },
                ],
                id="literal match_string and code fallback",
            ),
            pytest.param('<hierarchy><node text="Notice EX1"/></hierarchy>', [], id="regex metacharacters are literal"),
        ],
    )
    def test_matches_literal_substrings_code_fallback_and_context(self, optics, monkeypatch, page_source, expected):
        defs = ErrorDefinitions()
        defs.add_error("ERR_REGEX", match_string="[E.1]", description="Literal brackets", severity="medium")
        defs.add_error("ERR_CODE_ONLY", match_string="never-shown", description="Code fallback", severity="low")
        optics.add_error_definitions(defs)
        _set_page_source(optics, monkeypatch, lambda: (page_source, "ts"))

        assert optics.capture_and_detect(context_label="after_checkout", test_case="TC_Pay") == expected
