import asyncio
import base64
import pathlib
import threading

import cv2
import numpy as np
import pytest
from appium import webdriver as appium_webdriver
from fastapi import HTTPException
from fastapi.testclient import TestClient
from selenium.common.exceptions import WebDriverException

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer


def test_make_dependency_entry_refuses_a_storage_state_path():
    with pytest.raises(OpticsError) as err:
        expose_api._make_dependency_entry("playwright", {"capabilities": {"storage_state": "/etc/auth.json"}})
    assert err.value.code == Code.E0501

    state = {"cookies": [], "origins": []}
    entry = expose_api._make_dependency_entry("playwright", {"capabilities": {"storage_state": state}})
    assert entry["playwright"].capabilities["storage_state"] == state


@pytest.mark.parametrize("cfg", [{"url": "http://169.254.169.254/"}, {"capabilities": {"url": "10.0.0.5:3000"}}])
def test_a_remote_session_reads_only_the_servers_camera(cfg):
    with pytest.raises(OpticsError) as err:
        expose_api._make_dependency_entry("camera_screenshot", cfg)
    assert err.value.code == Code.E0501

    entry = expose_api._make_dependency_entry("camera_screenshot", {"capabilities": {"out_width": 1170}})
    assert entry["camera_screenshot"].capabilities == {"out_width": 1170}


def test_loggable_masks_storage_state():
    state = {"cookies": [{"name": "sid", "value": "secret-session"}], "origins": []}
    sources = {"driver_sources": [expose_api._make_dependency_entry("playwright", {"capabilities": {"storage_state": state}})]}

    logged = expose_api._loggable(sources)

    assert logged["driver_sources"][0]["playwright"]["capabilities"]["storage_state"] == "***"
    assert state["cookies"][0]["value"] == "secret-session"


@pytest.fixture
def client():
    return TestClient(expose_api.app)


@pytest.fixture
def session():
    """A session in the server's registry, as the start route leaves one, without a driver."""
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    yield expose_api.session_manager.get_session(session_id)
    expose_api.session_manager.terminate_session(session_id)


def test_stopping_a_session_that_does_not_exist_is_not_found(client):
    resp = client.delete("/v1/sessions/missing/stop")
    assert (resp.status_code, resp.json()["detail"]) == (404, expose_api.SESSION_NOT_FOUND)


def test_a_session_whose_app_does_not_close_is_still_stopped(client):
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    resp = client.delete(f"/v1/sessions/{session_id}/stop")
    assert (resp.status_code, resp.json()["status"]) == (200, "terminated")
    assert expose_api.session_manager.get_session(session_id) is None


@pytest.mark.parametrize(("cancelled", "error"), [(False, HTTPException), (True, asyncio.CancelledError)],
                         ids=["its app does not come to the front", "its request is cancelled while its driver opens"])
def test_a_session_that_does_not_start_ends_its_driver(monkeypatch, cancelled, error):
    opening, opened = threading.Event(), threading.Event()

    def new_session(_capabilities):
        opening.set()
        opened.wait(10)
    server = AppiumServer({"new_session": new_session, "current_package": "com.android.launcher",
                           "activate_app": WebDriverException("the app did not open")})
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example.app"}}
    before = set(expose_api.session_manager.sessions)

    async def start():
        request = asyncio.ensure_future(expose_api.create_session(
            expose_api.SessionConfig(driver_sources=[{"appium": appium}], elements_sources=[])))
        await asyncio.to_thread(opening.wait, 10)
        if cancelled:
            request.cancel()
            # A start that does not wait for its driver ends here, before the driver opens.
            await asyncio.wait([request], timeout=0.5)
        opened.set()
        with pytest.raises(error):
            await request
    asyncio.run(start())
    assert (server.commands("quit"), set(expose_api.session_manager.sessions)) == ([("quit",)], before)


BEDROCK = '{"anthropic": {"capabilities": {"model": "claude-sonnet-5-5", "platform": "bedrock"}}}'
OPENROUTER = """\
openai:
  url: https://openrouter.ai/api/v1
  capabilities: {model: anthropic/claude-sonnet-5-5, api_key_env: OPENROUTER_API_KEY}
"""


def _engine(url=None, **capabilities):
    return {"enabled": True, "url": url, "capabilities": capabilities}


def _served_llm_models(monkeypatch, env, session):
    """The llm_models of a session `optics serve` starts with self-heal on, ``env`` set and ``session`` in the request."""
    for name in (expose_api.ENV_LLM_PROVIDER, expose_api.ENV_LLM_MODEL, expose_api.ENV_LLM_CONFIG):
        monkeypatch.delenv(name, raising=False)
    for name, value in {expose_api.ENV_AI_SELF_HEAL: "1", **env}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer().remote)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example.app"}}
    request = expose_api.SessionConfig(driver_sources=[{"appium": appium}], elements_sources=[], **session)
    session_id = asyncio.run(expose_api.create_session(request)).session_id
    try:
        llm_models = expose_api.session_manager.get_session(session_id).config.llm_models
        return [{name: entry.model_dump() for name, entry in item.items()} for item in llm_models]
    finally:
        expose_api.session_manager.terminate_session(session_id)


@pytest.mark.parametrize(("env", "session", "llm_models"), [
    ({"OPTICS_LLM_PROVIDER": "openai", "OPTICS_LLM_MODEL": "gpt-5"}, {},
     [{"openai": _engine(model="gpt-5")}]),
    ({"OPTICS_LLM_CONFIG": BEDROCK, "OPTICS_LLM_PROVIDER": "openai"}, {},
     [{"anthropic": _engine(model="claude-sonnet-5-5", platform="bedrock")}]),
    ({"OPTICS_LLM_CONFIG": OPENROUTER}, {},
     [{"openai": _engine("https://openrouter.ai/api/v1", model="anthropic/claude-sonnet-5-5", api_key_env="OPENROUTER_API_KEY")}]),
    ({"OPTICS_LLM_CONFIG": BEDROCK}, {"llm_provider": "anthropic", "llm_model": "claude-opus-5-5"},
     [{"anthropic": _engine(model="claude-opus-5-5", platform="bedrock")}]),
    ({"OPTICS_LLM_CONFIG": OPENROUTER}, {"llm_provider": "gemini"},
     [{"gemini": _engine()}]),
], ids=["provider and model", "a full entry replaces the pair", "a yaml entry with a url",
        "the session changes the model", "another engine gets none of the operator's settings"])
def test_the_llm_engine_a_served_session_heals_with(monkeypatch, env, session, llm_models):
    assert _served_llm_models(monkeypatch, env, session) == llm_models


def _start_server():
    with TestClient(expose_api.app):
        pass


@pytest.mark.parametrize(("value", "problem"), [
    ("{anthropic: [", "could not be read as JSON or YAML"),
    ('{"openai": {"capabilities": {"api_key": !sk-secret ""}}}', "could not be read as JSON or YAML"),
    ('{"openai": {"capabilities": {"max_tokens": !!int sk-secret}}}', "could not be read as JSON or YAML"),
    ('{"openai": {"capabilities": {"model": !!timestamp sk-secret}}}', "could not be read as JSON or YAML"),
    ('["anthropic"]', "holds one llm_models entry"),
    ('{"claude": {"url": "https://sk-secret.example"}}', "not one of anthropic, gemini, openai"),
    ('{"openai": {"api_key": "sk-secret"}}', "takes only capabilities, enabled, url"),
    ('{"openai": {"url": ["sk-secret"]}}', "has a wrong url"),
], ids=["not yaml", "unknown tag", "bad int tag", "bad timestamp tag", "not one entry", "unknown engine",
        "unknown field", "wrong type"])
def test_a_bad_llm_config_stops_optics_serve_from_starting(monkeypatch, value, problem):
    monkeypatch.setenv(expose_api.ENV_LLM_CONFIG, value)
    with pytest.raises(OpticsError) as err:
        _start_server()
    assert (err.value.code, problem in err.value.summary) == (Code.E0501, True)
    assert "sk-secret" not in err.value.summary


def test_add_session_api_invalid_data_returns_400(client, session):
    resp = client.post(f"/v1/sessions/{session.session_id}/api", json={"collections": "bad"})
    assert resp.status_code == 400
    assert expose_api.MSG_INVALID_API_DATA in resp.json()["detail"]


@pytest.mark.parametrize(
    "path", ["/v1/sessions/missing/events", "/v1/sessions/missing/workspace/stream"]
)
def test_stream_endpoints_session_not_found_returns_404(client, path):
    resp = client.get(path)
    assert resp.status_code == 404
    assert resp.json()["detail"] == expose_api.SESSION_NOT_FOUND


@pytest.mark.parametrize(("name", "status"), [("my_btn", 200), ("../../etc/passwd", 400), ("a/b", 400), ("..", 400)])
def test_an_uploaded_template_is_stored_only_under_a_safe_name(client, session, name, status):
    raw = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    payload = {"name": name, "image_base64": base64.b64encode(raw).decode("ascii")}
    resp = client.post(f"/v1/sessions/{session.session_id}/templates", json=payload)
    assert resp.status_code == status
    stored = [pathlib.Path(p) for p in session.inline_templates.values()]
    expected = [(pathlib.Path(session._session_dir), raw)] if status == 200 else []
    assert [(p.parent, p.read_bytes()) for p in stored] == expected


@pytest.mark.parametrize(("token", "authorization", "path", "status"), [
    ("", None, "variables", 200),
    ("s3cret", None, "variables", 401),
    ("s3cret", "Bearer wrong", "variables", 401),
    ("s3cret", "Basic s3cret", "variables", 401),
    ("s3cret", "Bearer s3cret", "variables", 200),
    ("s3cret", None, "/health", 200),
], ids=["no token set", "no credential", "wrong token", "wrong scheme", "right token", "health check"])
def test_a_set_api_token_guards_every_route_but_the_health_check(monkeypatch, client, session, token, authorization, path, status):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    headers = {"Authorization": authorization} if authorization else {}
    url = path if path.startswith("/") else f"/v1/sessions/{session.session_id}/{path}"
    resp = client.get(url, headers=headers)
    assert resp.status_code == status
    if status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_a_new_session_has_no_variables(client, session):
    resp = client.get(f"/v1/sessions/{session.session_id}/variables")
    assert resp.status_code == 200
    assert resp.json()["variables"] == {}
