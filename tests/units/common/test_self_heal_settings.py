"""The llm_models entry a serve/mcp session runs with, from its request and the operator's environment."""
import json

import pytest

from optics_framework.common import expose_api
from optics_framework.common.error import OpticsError
from optics_framework.common.logging_config import mask_secrets
from optics_framework.common.expose_api import ENV_LLM_CONFIG, SessionConfig

pytestmark = pytest.mark.white_box

BEDROCK = {"anthropic": {"capabilities": {"model": "a-model", "platform": "bedrock"}}}


@pytest.fixture
def operator(monkeypatch):
    """Set what the operator put in the process environment."""
    def set_env(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
    monkeypatch.delenv(ENV_LLM_CONFIG, raising=False)
    return set_env


def resolve(config=None):
    return expose_api._resolve_self_heal_settings(config or SessionConfig(ai_self_heal=True))


def test_without_the_operator_entry_a_session_still_picks_its_provider_and_model(operator):
    _, llm_models = resolve(SessionConfig(ai_self_heal=True, llm_provider="openai", llm_model="gpt-5"))

    assert list(llm_models[0]) == ["openai"]
    assert llm_models[0]["openai"].capabilities == {"model": "gpt-5"}


@pytest.mark.parametrize("written", [
    pytest.param(json.dumps(BEDROCK), id="as JSON"),
    pytest.param("anthropic:\n  capabilities:\n    model: a-model\n    platform: bedrock\n", id="as YAML"),
])
def test_the_operator_entry_carries_capabilities_a_provider_and_model_cannot(operator, written):
    operator(**{ENV_LLM_CONFIG: written})

    enabled, llm_models = resolve()

    assert enabled
    assert llm_models[0]["anthropic"].capabilities == {"model": "a-model", "platform": "bedrock"}


def test_the_operator_entry_carries_a_url_and_the_name_of_the_key_to_read(operator):
    operator(**{ENV_LLM_CONFIG: json.dumps(
        {"openai": {"url": "https://openrouter.ai/api/v1", "capabilities": {"api_key_env": "OPENROUTER_API_KEY"}}}
    )})

    _, llm_models = resolve()

    entry = llm_models[0]["openai"]
    assert entry.url == "https://openrouter.ai/api/v1"
    assert entry.capabilities["api_key_env"] == "OPENROUTER_API_KEY"
    assert entry.enabled


def test_the_operator_entry_replaces_the_provider_and_model_a_session_asked_for(operator, caplog):
    operator(**{ENV_LLM_CONFIG: json.dumps(BEDROCK)})

    _, llm_models = resolve(SessionConfig(ai_self_heal=True, llm_provider="openai", llm_model="gpt-5"))

    assert list(llm_models[0]) == ["anthropic"]
    assert "llm_provider and llm_model are ignored" in caplog.text


def test_a_session_can_still_turn_self_heal_off(operator):
    operator(**{ENV_LLM_CONFIG: json.dumps(BEDROCK)})

    enabled, llm_models = resolve(SessionConfig(ai_self_heal=False))

    assert (enabled, llm_models) == (False, [])


@pytest.mark.parametrize("written, complaint", [
    pytest.param("{", "not valid JSON or YAML", id="neither JSON nor YAML"),
    pytest.param(json.dumps({"openai": {}, "gemini": {}}), "must hold one llm_models entry", id="two entries"),
    pytest.param(json.dumps(["openai"]), "must hold one llm_models entry", id="a list"),
    pytest.param(json.dumps({"openai": "gpt-5"}), "must be a mapping", id="a bare value for the entry"),
    pytest.param(json.dumps({"openai": {"model": "gpt-5"}}), "takes only url, capabilities", id="a capability at the top level"),
    pytest.param(json.dumps({"openai": {"enabled": False}}), "takes only url, capabilities", id="an enabled switch"),
    pytest.param('{"opnai": {}}', "must name one of the LLM engines anthropic, gemini, openai", id="an engine that does not exist"),
    pytest.param('{"appium": {}}', "must name one of the LLM engines", id="an engine of another kind"),
    pytest.param('{"__init__": {}}', "must name one of the LLM engines", id="a module that is no engine"),
    pytest.param("{1: {}}", "must hold one llm_models entry", id="a provider that is not a name"),
    pytest.param("{openai: {1: 2, model: x}}", "takes only url, capabilities", id="keys of mixed types"),
    pytest.param("openai: 2026-99-99", "not valid JSON or YAML", id="an impossible date"),
])
def test_an_entry_the_operator_mistyped_is_refused_not_ignored(operator, written, complaint):
    operator(**{ENV_LLM_CONFIG: written})

    with pytest.raises(OpticsError, match=complaint):
        resolve()


def test_a_secret_in_the_operator_entry_is_masked_in_logs(operator):
    operator(**{ENV_LLM_CONFIG: json.dumps({"openai": {"capabilities": {"api_key": "sk-not-a-real-key"}}})})

    resolve()

    assert "sk-not-a-real-key" not in mask_secrets("calling openai with sk-not-a-real-key")


@pytest.mark.parametrize("written", [
    pytest.param('{"openai": {"capabilities": {"api_key": "sk-hidden" "x": 1}}}', id="a syntax error beside the key"),
    pytest.param('{"openai": {"url": ["sk-hidden"]}}', id="a url of the wrong type"),
    pytest.param('{"openai": {"sk-hidden": 1}}', id="an unknown setting"),
    pytest.param('{"sk-hidden": "x"}', id="a provider"),
    pytest.param('{"sk-hidden": {}}', id="an engine that does not exist"),
])
def test_a_refusal_quotes_nothing_from_the_entry_to_the_caller(operator, written):
    operator(**{ENV_LLM_CONFIG: written})

    with pytest.raises(OpticsError) as refused:
        resolve()

    assert "sk-hidden" not in str(refused.value.to_payload())
    assert refused.value.__cause__ is None
