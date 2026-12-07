"""Service defaults are checked before either server accepts clients."""
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.error import Code, OpticsError


@pytest.fixture
def start_service(surface):
    with ExitStack() as stack:
        if surface == "serve":
            yield lambda: stack.enter_context(TestClient(expose_api.app))
        else:
            pytest.importorskip("fastmcp")
            from optics_framework.helper import mcp_server
            yield lambda: mcp_server.build_server("core")


@pytest.mark.parametrize("surface", ["serve", "mcp"])
@pytest.mark.parametrize(("enabled", "provider", "model", "ready"), [
    (True, "openai", None, False), (True, "openai", "test-model", False),
    (True, "unknown-engine", None, False), (False, "unknown-engine", None, False),
    (True, "openai", "test-model", True),
], ids=["missing-model", "missing-key", "missing-engine", "disabled", "configured"])
def test_service_defaults_refuse_an_unavailable_engine_without_starting_a_session(monkeypatch, start_service, enabled, provider, model, ready):
    pytest.importorskip("openai")
    monkeypatch.setenv("OPTICS_AI_SELF_HEAL", "1" if enabled else "0")
    monkeypatch.setenv("OPTICS_LLM_PROVIDER", provider)
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPTICS_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    if model:
        monkeypatch.setenv("OPTICS_LLM_MODEL", model)
    if ready:
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    before = set(expose_api.session_manager.sessions)
    if enabled and not ready:
        with pytest.raises(OpticsError) as caught:
            start_service()
        assert caught.value.code == Code.E0603
        assert "provider and model settings" in caught.value.hint
    else:
        assert start_service() is not None
    assert set(expose_api.session_manager.sessions) == before
