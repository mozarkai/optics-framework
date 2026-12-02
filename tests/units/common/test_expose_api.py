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


# --- a server a team can share: per-caller tokens, session ownership, limits ---

TEAM = "alice:tok-alice,ci:tok-ci"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def team(monkeypatch):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, TEAM)


@pytest.fixture
def alices_session(team):
    manager = expose_api.session_manager
    session_id = manager.create_session(Config(), None, None, None, None, owner="alice")
    yield manager.get_session(session_id)
    manager.terminate_session(session_id)


def test_api_callers_reads_both_variables(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "solo")
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, " alice : a:b , ,ci:tok ")
    assert http_guard.api_callers() == [("default", "solo"), ("alice", "a:b"), ("ci", "tok")]


@pytest.mark.parametrize("value", ["alice", ":tok", "alice:", "a:t,a:u", "a:t,b:t"], ids=["no token", "no name", "empty token", "repeated name", "repeated token"])
def test_a_malformed_token_list_is_refused_not_skipped(monkeypatch, value):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, value)
    with pytest.raises(OpticsError) as err:
        http_guard.api_callers()
    assert err.value.code == Code.E0501


@pytest.mark.parametrize(("token", "status"), [("tok-alice", 200), ("tok-ci", 404), ("nope", 401), (None, 401)], ids=["owner", "another caller", "wrong token", "no token"])
def test_a_session_belongs_to_the_caller_that_made_it(client, alices_session, token, status):
    headers = _auth(token) if token else {}
    assert client.get(f"/v1/sessions/{alices_session.session_id}/variables", headers=headers).status_code == status


def test_another_caller_cannot_end_a_session_and_sees_the_same_404_as_for_a_missing_one(client, alices_session):
    url = f"/v1/sessions/{alices_session.session_id}/stop"
    foreign = client.delete(url, headers=_auth("tok-ci"))
    missing = client.delete("/v1/sessions/no-such-session/stop", headers=_auth("tok-ci"))
    assert (foreign.status_code, foreign.json()) == (missing.status_code, {"detail": expose_api.SESSION_NOT_FOUND})
    assert expose_api.session_manager.get_session(alices_session.session_id) is alices_session


def test_a_single_api_token_is_one_caller_named_default(monkeypatch, client):
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")
    manager = expose_api.session_manager
    session_id = manager.create_session(Config(), None, None, None, None, owner=http_guard.DEFAULT_CALLER)
    try:
        assert client.get(f"/v1/sessions/{session_id}/variables", headers=_auth("s3cret")).status_code == 200
    finally:
        manager.terminate_session(session_id)


def test_a_request_marks_its_session_as_in_use(client, alices_session):
    alices_session.last_active = 0.0
    client.get(f"/v1/sessions/{alices_session.session_id}/variables", headers=_auth("tok-alice"))
    assert alices_session.last_active > 0.0


@pytest.fixture
def manager():
    manager = expose_api.SessionManager()
    yield manager
    manager.terminate_all()


def _new(manager, owner):
    return manager.create_session(Config(), None, None, None, None, owner=owner)


def test_a_caller_is_held_to_its_session_limit_and_others_are_not(monkeypatch, manager):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS_PER_CALLER", "2")
    _new(manager, "alice")
    _new(manager, "alice")
    with pytest.raises(expose_api.SessionLimitError, match="alice"):
        _new(manager, "alice")
    _new(manager, "ci")
    assert len(manager.sessions) == 3


def test_the_server_is_held_to_its_total_limit(monkeypatch, manager):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "2")
    _new(manager, "alice")
    _new(manager, "ci")
    with pytest.raises(expose_api.SessionLimitError):
        _new(manager, "ci")


def test_a_session_that_fails_to_open_gives_back_its_place(monkeypatch, manager):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS_PER_CALLER", "1")
    with monkeypatch.context() as broken:
        broken.setattr("optics_framework.common.session_manager.Session", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            _new(manager, "alice")
    assert manager._pending == {}
    _new(manager, "alice")


def test_no_limit_is_set_by_default(manager):
    for _ in range(3):
        _new(manager, "alice")
    assert len(manager.sessions) == 3


def test_a_bad_limit_is_refused(monkeypatch):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "many")
    with pytest.raises(ValueError, match="OPTICS_MAX_SESSIONS"):
        expose_api.env_limit("OPTICS_MAX_SESSIONS")


def test_the_start_route_answers_429_at_the_limit(monkeypatch, client, alices_session):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS_PER_CALLER", "1")
    resp = client.post("/v1/sessions/start", json={}, headers=_auth("tok-alice"))
    assert resp.status_code == 429
    assert "alice" in resp.json()["detail"]
    assert resp.headers["Retry-After"]


def test_an_idle_session_is_ended_and_a_busy_one_is_not(manager):
    idle, streamed, running, fresh = (manager.get_session(_new(manager, "alice")) for _ in range(4))
    for s in (idle, streamed, running):
        s.last_active = 0.0
    streamed.streams = 1
    asyncio.run(running.keyword_lock.acquire())

    assert manager.reap_idle(ttl=60) == [idle.session_id]
    assert set(manager.sessions) == {streamed.session_id, running.session_id, fresh.session_id}
