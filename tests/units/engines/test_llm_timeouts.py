"""LLM configuration rejects timeouts before creating the provider client."""
import pytest

pytest.importorskip("openai")
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.llm_models import openai as provider  # noqa: E402


@pytest.mark.parametrize("timeout", ["nan", "inf", "-inf", "1e309", "soon", 0, -1, pytest.param(10**400, id="integer-overflow")])
def test_a_non_finite_or_non_positive_timeout_refuses_the_engine(monkeypatch, timeout):
    clients = []
    monkeypatch.setattr(provider, "OpenAI", lambda **options: clients.append(options))
    config = {"url": "http://model.test/v1", "capabilities": {"model": "fixture-model", "timeout_s": timeout}}
    with pytest.raises(OpticsError) as caught:
        provider.OpenAILLM(config)
    assert caught.value.code == Code.E0601
    assert "capabilities.timeout_s" in caught.value.message
    assert clients == []


@pytest.mark.parametrize(("timeout", "expected"), [(None, 60.0), ("0.25", 0.25), ("120", 120.0)])
def test_finite_positive_timeouts_reach_the_provider_client(monkeypatch, timeout, expected):
    clients = []
    monkeypatch.setattr(provider, "OpenAI", lambda **options: clients.append(options))
    caps = {"model": "fixture-model"}
    if timeout is not None:
        caps["timeout_s"] = timeout
    provider.OpenAILLM({"url": "http://model.test/v1", "capabilities": caps})
    assert clients[0]["timeout"] == expected
