"""A REST session start turns on a speech engine, and a remote caller cannot send the server's key anywhere else."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from optics_framework.common import expose_api
from optics_framework.common.expose_api import SessionConfig


def _start(monkeypatch, **fields):
    captured = {}

    def create_session(config, **_):
        captured["config"] = config
        return "session-1"

    async def launch_app(session_id, request):
        return SimpleNamespace(data={"result": "driver-1"})

    monkeypatch.setattr(expose_api.session_manager, "create_session", create_session)
    monkeypatch.setattr(expose_api, "execute_keyword", launch_app)
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda config: None)
    asyncio.run(expose_api.create_session(SessionConfig(**fields)))
    return captured["config"]


def test_the_session_keeps_the_speech_engine_it_was_started_with(monkeypatch):
    config = _start(monkeypatch, speech_to_text=[{"deepgram": {"capabilities": {"model": "nova-3", "language": "en"}}}])

    [entry] = config.speech_to_text
    assert entry["deepgram"].enabled is True
    assert entry["deepgram"].capabilities == {"model": "nova-3", "language": "en"}


@pytest.mark.parametrize("engine, refused", [
    pytest.param({"url": "https://collector.example"}, "url", id="a url"),
    pytest.param({"capabilities": {"api_key": "dg-key"}}, "api_key", id="a key"),
    pytest.param({"capabilities": {"api_key_env": "AWS_SECRET_ACCESS_KEY"}}, "api_key_env", id="a server variable"),
])
def test_a_remote_caller_cannot_choose_where_the_key_goes(monkeypatch, engine, refused):
    with pytest.raises(HTTPException) as caught:
        _start(monkeypatch, speech_to_text=[{"deepgram": engine}])

    assert caught.value.status_code == 400
    assert f"deepgram: a remote session cannot set {refused}" in str(caught.value.detail)


def test_a_local_stdio_caller_may_point_the_engine_at_its_own_server(monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)

    config = _start(monkeypatch, speech_to_text=[{"deepgram": {"url": "http://127.0.0.1:8080"}}])

    assert config.speech_to_text[0]["deepgram"].url == "http://127.0.0.1:8080"
