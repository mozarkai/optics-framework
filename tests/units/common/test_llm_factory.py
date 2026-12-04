"""Regression tests for LLM engine initialization fallback."""

import logging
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


@pytest.mark.parametrize(
    ("code", "message", "warning"),
    [
        (Code.E0601, "Failed to initialize SDK client: provider detail", "Failed to initialize SDK client"),
        (Code.E0601, "Unknown module requested: 'gemni'", "Unknown module requested: 'gemni'"),
        (Code.E0501, "Cannot read credentials_path", "Cannot read credentials_path"),
    ],
)
def test_startup_logging_reports_provider_failure(code, message, warning, caplog, internal_log):
    failure = OpticsError(code, message=message)
    with caplog.at_level(logging.DEBUG, logger="optics.internal"):
        with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[failure, Mock(spec=LLMInterface)]):
            LLMFactory.get_driver([{"broken": {}}, {"healthy": {}}])

    assert ("WARNING", f"Skipping LLM engine 'broken' ({code}): {warning}") in internal_log
    assert ("DEBUG", f"LLM engine 'broken' startup failure: {message}") in internal_log


def test_unexpected_programming_error_is_not_suppressed():
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=RuntimeError("unexpected")):
        with pytest.raises(RuntimeError, match="unexpected"):
            LLMFactory.get_driver([{"first": {}}])
