"""Regression tests for LLM engine initialization fallback."""

import logging
from unittest.mock import Mock, patch

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import LLMFactory
from optics_framework.common.llm_interface import LLMInterface


def _constructor_outcomes(outcomes):
    """Return constructor behavior determined by the configured provider."""

    def create(config, *_args, **_kwargs):
        outcome = outcomes[next(iter(config))]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return create


@pytest.mark.parametrize("failure_index", [0, 1, 2])
def test_failed_provider_does_not_discard_healthy_providers(failure_index):
    configs = [{"first": {}}, {"second": {}}, {"third": {}}]
    providers = [Mock(spec=LLMInterface) for _ in configs]
    outcomes = providers.copy()
    outcomes[failure_index] = OpticsError(Code.E0501, message="Missing API key")

    with patch.object(
        LLMFactory, "create_instance_dynamic",
        side_effect=_constructor_outcomes(dict(zip(("first", "second", "third"), outcomes))),
    ):
        fallback = LLMFactory.get_driver(configs)

    expected = [provider for index, provider in enumerate(providers) if index != failure_index]
    assert fallback.instances == expected
    assert fallback.active_instance is expected[0]


@pytest.mark.parametrize(
    ("first_code", "expected_code", "expected_message"),
    [
        (Code.E0603, Code.E0601, "Missing engine"),
        (Code.E0501, Code.E0501, "Incomplete config"),
    ],
)
def test_all_failed_providers_preserve_fatal_config_error(first_code, expected_code, expected_message):
    first = OpticsError(first_code, message="Incomplete config")
    last = OpticsError(Code.E0601, message="Missing engine")
    with patch.object(
        LLMFactory, "create_instance_dynamic",
        side_effect=_constructor_outcomes({"first": first, "second": last}),
    ):
        with pytest.raises(OpticsError, match=expected_message) as caught:
            LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert caught.value.code == expected_code


def test_healthy_providers_keep_configured_order():
    first, second = Mock(spec=LLMInterface), Mock(spec=LLMInterface)
    with patch.object(
        LLMFactory, "create_instance_dynamic",
        side_effect=_constructor_outcomes({"first": first, "second": second}),
    ):
        fallback = LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert fallback.instances == [first, second]
    assert fallback.active_instance is first


def test_empty_configuration_preserves_empty_fallback():
    assert LLMFactory.get_driver([]).instances == []


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (Code.E0601, "Failed to initialize SDK client: api_key=test-secret"),
        (Code.E0601, "Unknown module requested: 'gemni'"),
        (Code.E0501, "Cannot read credentials_path"),
    ],
)
def test_startup_logging_reports_provider_failure(code, message, caplog, internal_log):
    failure = OpticsError(code, message=message)
    with caplog.at_level(logging.DEBUG, logger="optics.internal"):
        with patch.object(
            LLMFactory, "create_instance_dynamic",
            side_effect=_constructor_outcomes({"broken": failure, "healthy": Mock(spec=LLMInterface)}),
        ):
            LLMFactory.get_driver([{"broken": {}}, {"healthy": {}}])

    assert ("WARNING", f"Skipping LLM engine 'broken' ({code})") in internal_log
    assert all(message not in text for _, text in internal_log)
    assert all("test-secret" not in text for _, text in internal_log)


def test_unexpected_programming_error_is_not_suppressed():
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=RuntimeError("unexpected")):
        with pytest.raises(RuntimeError, match="unexpected"):
            LLMFactory.get_driver([{"first": {}}])


def test_escalation_uses_the_first_working_engine_settings(monkeypatch):
    # Use both actual provider constructors; only their external clients are stubbed.
    from types import SimpleNamespace
    from optics_framework.engines.llm_models import anthropic, openai

    monkeypatch.setattr(anthropic, 'anthropic_sdk', None)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_BASE_URL', raising=False)
    monkeypatch.setattr(openai, 'OpenAI', lambda **kwargs: SimpleNamespace(**kwargs))
    settings = {'enabled': True, 'url': 'http://localhost:11434/v1',
                'capabilities': {'model': 'local-model', 'max_tokens': 345}}
    fallback = LLMFactory.get_driver([
        {'anthropic': {'enabled': True, 'capabilities': {'model': 'cloud-model'}}},
        {'openai': settings},
    ])
    assert fallback.active_instance.model_name == 'local-model'
    escalation = fallback.with_model('local-escalation-model')
    assert isinstance(escalation, openai.OpenAILLM)
    assert escalation.model_name == 'local-escalation-model'
    assert escalation.client.base_url == settings['url']
    assert escalation.max_tokens == 345
    assert settings['capabilities']['model'] == 'local-model'
    assert fallback.with_model('') is None
    fallback.end_session()
    assert fallback.with_model('new') is None


def test_live_run_accepts_primary_fallback_without_escalation(monkeypatch):
    from types import SimpleNamespace
    from optics_framework.common.config_handler import Config
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.nl_agent import AgentResult, NaturalLanguageAgent
    from optics_framework.helper.live import LiveController

    # No device or model network is needed to exercise the controller's wiring.
    llm = InstanceFallback([SimpleNamespace()])
    ctrl = LiveController.__new__(LiveController)
    ctrl._nl_agent = None
    ctrl.config = Config()
    ctrl.keyword_map = {}
    ctrl._action_keyword = SimpleNamespace(ai_self_heal_enabled=False)
    ctrl.session = SimpleNamespace(audio=None, optics=SimpleNamespace(
        get_llm=lambda: llm, get_decider=lambda: None))
    monkeypatch.setattr(ctrl, '_trace_instruction', lambda *args: None)
    monkeypatch.setattr(ctrl, '_use_session_secrets', lambda: None)
    monkeypatch.setattr(ctrl, '_commit', lambda result: None)
    monkeypatch.setattr(NaturalLanguageAgent, 'run', lambda self, *args, **kwargs:
                        AgentResult(status='done', successful_steps=[], message='OK'))
    result = ctrl.run_natural_language('do it', on_step=lambda _: None)
    assert result.status == 'PASS'
    assert ctrl._nl_agent.llm is llm
    assert ctrl._nl_agent.escalation_llm is None
