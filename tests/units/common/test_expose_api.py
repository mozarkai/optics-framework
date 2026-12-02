import asyncio
import base64
import hashlib
import pathlib
import threading

import cv2
import numpy as np
import pytest
import yaml
from appium import webdriver as appium_webdriver
from fastapi import FastAPI, HTTPException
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


@pytest.fixture
def start(monkeypatch, client):
    """Start a session through ``POST /v1/sessions/start`` with these headers, its app launch stubbed; ended after the test."""
    async def launched(_session_id, _request):
        return expose_api.ExecutionResponse(execution_id="launch", status=expose_api.STATUS_SUCCESS)

    monkeypatch.setattr(expose_api, "execute_keyword", launched)
    started = []

    def start_with(headers):
        resp = client.post("/v1/sessions/start", headers=headers, json={"driver_sources": [], "elements_sources": []})
        assert resp.status_code == 200
        started.append(resp.json()["session_id"])
        return started[-1]

    yield start_with
    for session_id in started:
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
def test_a_set_api_token_guards_every_route_but_the_health_check(monkeypatch, client, start, token, authorization, path, status):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    session_id = start({"Authorization": f"Bearer {token}"} if token else {})
    headers = {"Authorization": authorization} if authorization else {}
    url = path if path.startswith("/") else f"/v1/sessions/{session_id}/{path}"
    resp = client.get(url, headers=headers)
    assert resp.status_code == status
    if status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"


KEYS = {"alice": "alice-key", "bob": "bob-key"}


def _sha256(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture
def keys(monkeypatch, tmp_path):
    """An ``OPTICS_API_KEYS_FILE`` naming alice and bob by the hashes of their keys."""
    path = tmp_path / "keys.yaml"
    path.write_text(yaml.safe_dump({"callers": [{"name": name, "key_sha256": _sha256(key)} for name, key in KEYS.items()]}))
    monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(path))


@pytest.mark.parametrize(("authorization", "status"), [
    ("Bearer alice-key", 200),
    ("Bearer carol-key", 401),
    ("Bearer ", 401),
    (None, 401),
], ids=["a listed key", "a key it does not list", "an empty key", "no credential"])
def test_a_keys_file_lets_in_only_the_keys_it_lists(client, keys, authorization, status):
    resp = client.get("/v1/keywords", headers={"Authorization": authorization} if authorization else {})
    assert resp.status_code == status


@pytest.mark.parametrize(("listed", "token"), [
    ({"callers": [{"name": "alice", "key_sha256": _sha256("alice-key")}]}, "s3cret"),
    ({"callers": [{"name": "alice", "key_sha256": "alice-key"}]}, ""),
    ({"callers": [{"name": "alice", "key": "alice-key"}]}, ""),
    ({"callers": [{"name": "alice", "key_sha256": _sha256("alice-key")}, {"name": "alice", "key_sha256": _sha256("bob-key")}]}, ""),
    ({"callers": [{"name": "alice", "key_sha256": _sha256("alice-key")}, {"name": "bob", "key_sha256": _sha256("alice-key")}]}, ""),
    ({"callers": [{"name": "alice", "key_sha256": _sha256("")}]}, ""),
    ({"callers": []}, ""),
    (None, ""),
    (f"callers:\n  - name: alice\n    key_sha256: {_sha256('alice-key')}\n    name: bob\n", ""),
    (f"callers:\n  - name: alice\n    key_sha256: {_sha256('alice-key')}\ncallers:\n  - name: bob\n    key_sha256: {_sha256('bob-key')}\n", ""),
], ids=["a shared token as well", "a key in place of its hash", "a key under another name", "a name twice",
        "a key twice", "the hash of an empty key", "no callers", "no file", "a field twice in one caller",
        "the callers list twice"])
def test_a_keys_setting_the_server_cannot_use_stops_it_at_start(monkeypatch, tmp_path, listed, token):
    path = tmp_path / "keys.yaml"
    if listed is not None:
        path.write_text(listed if isinstance(listed, str) else yaml.safe_dump(listed))
    monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(path))
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    app = FastAPI()
    with pytest.raises(OpticsError) as err:
        http_guard.add_http_guards(app)
    assert err.value.code == Code.E0501
    assert "alice-key" not in str(err.value)


def _bearer(name: str) -> dict:
    return {"Authorization": f"Bearer {KEYS[name]}"}


# Read from the app, so a session route added later without the ownership check fails the test below.
SESSION_ROUTES = sorted(
    (method, route.path) for route in expose_api.app.routes
    if route.path.startswith("/v1/sessions/{session_id}/") for method in route.methods
)


@pytest.mark.parametrize(("method", "path"), SESSION_ROUTES, ids=[f"{method} {path}" for method, path in SESSION_ROUTES])
def test_a_caller_can_neither_use_nor_stop_another_callers_session(client, keys, start, method, path):
    session_id = start(_bearer("alice"))
    resp = client.request(method, path.replace("{session_id}", session_id), headers=_bearer("bob"), json={})
    assert (resp.status_code, resp.json()["detail"]) == (404, expose_api.SESSION_NOT_FOUND)
    assert client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer("alice")).status_code == 200


def test_a_new_session_has_no_variables(client, session):
    resp = client.get(f"/v1/sessions/{session.session_id}/variables")
    assert resp.status_code == 200
    assert resp.json()["variables"] == {}
