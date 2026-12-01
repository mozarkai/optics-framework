"""Regression tests for LLM engine initialization fallback."""

from unittest.mock import patch, sentinel

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import LLMFactory


@pytest.mark.parametrize("failure_index", [0, 1, 2])
def test_failed_provider_does_not_discard_healthy_providers(failure_index):
    configs = [{"first": {}}, {"second": {}}, {"third": {}}]
    providers = [sentinel.first, sentinel.second, sentinel.third]
    outcomes = providers.copy()
    outcomes[failure_index] = OpticsError(Code.E0501, message="Missing API key")

    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=outcomes) as create:
        fallback = LLMFactory.get_driver(configs)

    expected = [provider for index, provider in enumerate(providers) if index != failure_index]
    assert fallback.instances == expected
    assert fallback.active_instance is expected[0]
    assert [call.args[0] for call in create.call_args_list] == configs


def test_all_failed_providers_raise_last_error():
    first = OpticsError(Code.E0501, message="Missing API key")
    last = OpticsError(Code.E0601, message="Missing engine")
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[first, last]) as create:
        with pytest.raises(OpticsError) as caught:
            LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert caught.value is last
    assert create.call_count == 2


def test_healthy_providers_keep_configured_order():
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=[sentinel.first, sentinel.second]):
        fallback = LLMFactory.get_driver([{"first": {}}, {"second": {}}])

    assert fallback.instances == [sentinel.first, sentinel.second]
    assert fallback.active_instance is sentinel.first


def test_empty_configuration_preserves_empty_fallback():
    with patch.object(LLMFactory, "create_instance_dynamic") as create:
        fallback = LLMFactory.get_driver([])

    assert fallback.instances == []
    create.assert_not_called()


def test_unexpected_programming_error_is_not_suppressed():
    with patch.object(LLMFactory, "create_instance_dynamic", side_effect=RuntimeError("unexpected")):
        with pytest.raises(RuntimeError, match="unexpected"):
            LLMFactory.get_driver([{"first": {}}])
