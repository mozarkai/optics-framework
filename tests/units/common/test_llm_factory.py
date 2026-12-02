"""Regression tests for LLM engine initialization fallback."""

from unittest.mock import Mock, patch

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import LLMFactory
from optics_framework.common.llm_interface import LLMInterface


@pytest.mark.parametrize("failure_index", [0, 1, 2])
def test_failed_provider_does_not_discard_healthy_providers(failure_index):
    configs = [{"first": {}}, {"second": {}}, {"third": {}}]
    providers = [Mock(spec=LLMInterface) for _ in configs]
    outcomes = providers.copy()
    outcomes[failure_index] = OpticsError(Code.E0501, message="Missing API key")

    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=outcomes):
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
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[first, last]):
        with pytest.raises(OpticsError, match=expected_message) as caught:
            LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert caught.value.code == expected_code


def test_healthy_providers_keep_configured_order():
    first, second = Mock(spec=LLMInterface), Mock(spec=LLMInterface)
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[first, second]):
        fallback = LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert fallback.instances == [first, second]
    assert fallback.active_instance is first


def test_empty_configuration_preserves_empty_fallback():
    assert LLMFactory.get_driver([]).instances == []


def test_skip_warning_explains_failure_without_logging_sdk_details(caplog):
    failure = OpticsError(Code.E0601, message="Failed to initialize SDK client: private detail")
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[failure, Mock(spec=LLMInterface)]):
        LLMFactory.get_driver([{"broken": {}}, {"healthy": {}}])

    assert "Skipping LLM engine 'broken' (E0601): client initialization failed" in caplog.text
    assert "private detail" not in caplog.text


def test_unexpected_programming_error_is_not_suppressed():
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=RuntimeError("unexpected")):
        with pytest.raises(RuntimeError, match="unexpected"):
            LLMFactory.get_driver([{"first": {}}])
