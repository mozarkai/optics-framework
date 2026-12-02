import asyncio
import base64
import pathlib
import threading

import cv2
import numpy as np
import pytest
from fastapi import FastAPI, HTTPException, Request
from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient
from selenium.common.exceptions import WebDriverException

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer
from optics_framework.common.session_manager import SessionLimitError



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
def client(monkeypatch):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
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

def test_a_set_api_token_guards_every_route_but_the_health_check(
    monkeypatch, client, session, token, authorization, path, status
):
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)

    headers = {"Authorization": authorization} if authorization else {}
    url = path if path.startswith("/") else f"/v1/sessions/{session.session_id}/{path}"

    resp = client.get(url, headers=headers)

    assert resp.status_code == status
    if status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"



@pytest.mark.parametrize(
    ("authorization", "expected_status", "expected_caller"),
    [
        ("Bearer token-a", 200, "team-a"),
        ("Bearer token-b", 200, "team-b"),
        ("Bearer invalid", 401, None),
        ("Basic token-a", 401, None),
    ],
)
def test_multi_caller_tokens_authenticate_and_set_caller_identity(
    monkeypatch, authorization, expected_status, expected_caller
):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    app = FastAPI()
    app.add_middleware(http_guard.TokenGuard)

    @app.get("/identity")
    async def identity(request: Request):
        return {"caller_id": request.state.caller_id}

    with TestClient(app) as guarded_client:
        response = guarded_client.get(
            "/identity",
            headers={"Authorization": authorization},
        )

    assert response.status_code == expected_status

    if expected_status == 200:
        assert response.json()["caller_id"] == expected_caller
    else:
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_multi_caller_tokens_take_precedence_over_legacy_token(monkeypatch):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a"}',
    )
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "legacy-token")

    app = FastAPI()
    app.add_middleware(http_guard.TokenGuard)

    @app.get("/identity")
    async def identity(request: Request):
        return {"caller_id": request.state.caller_id}

    with TestClient(app) as guarded_client:
        legacy_response = guarded_client.get(
            "/identity",
            headers={"Authorization": "Bearer legacy-token"},
        )
        multi_response = guarded_client.get(
            "/identity",
            headers={"Authorization": "Bearer token-a"},
        )

    assert legacy_response.status_code == 401
    assert multi_response.status_code == 200
    assert multi_response.json()["caller_id"] == "team-a"




def test_a_new_session_has_no_variables(client, session):
    resp = client.get(f"/v1/sessions/{session.session_id}/variables")
    assert resp.status_code == 200
    assert resp.json()["variables"] == {}


def test_a_caller_cannot_read_another_callers_session(monkeypatch, client):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    session_id = expose_api.session_manager.create_session(
        Config(), None, None, None, None, owner_id="team-a"
    )

    try:
        owner_response = client.get(
            f"/v1/sessions/{session_id}/variables",
            headers={"Authorization": "Bearer token-a"},
        )
        other_response = client.get(
            f"/v1/sessions/{session_id}/variables",
            headers={"Authorization": "Bearer token-b"},
        )
    finally:
        expose_api.session_manager.terminate_session(session_id)

    assert owner_response.status_code == 200
    assert other_response.status_code == 404
    assert other_response.json()["detail"] == expose_api.SESSION_NOT_FOUND


@pytest.mark.parametrize(
    "endpoint",
    ["events", "workspace/stream"],
)
def test_a_caller_cannot_stream_another_callers_session(
    monkeypatch, client, endpoint
):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    session_id = expose_api.session_manager.create_session(
        Config(), None, None, None, None, owner_id="team-a"
    )

    try:
        response = client.get(
            f"/v1/sessions/{session_id}/{endpoint}",
            headers={"Authorization": "Bearer token-b"},
        )

        assert response.status_code == 404
        assert response.json()["detail"] == expose_api.SESSION_NOT_FOUND
    finally:
        expose_api.session_manager.terminate_session(session_id)





def test_a_caller_cannot_terminate_another_callers_session(monkeypatch, client):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    session_id = expose_api.session_manager.create_session(
        Config(), None, None, None, None, owner_id="team-a"
    )

    try:
        other_response = client.delete(
            f"/v1/sessions/{session_id}/stop",
            headers={"Authorization": "Bearer token-b"},
        )

        assert other_response.status_code == 404
        assert expose_api.session_manager.get_session(session_id) is not None

        owner_response = client.delete(
            f"/v1/sessions/{session_id}/stop",
            headers={"Authorization": "Bearer token-a"},
        )

        assert owner_response.status_code == 200
        assert expose_api.session_manager.get_session(session_id) is None
    finally:
        if expose_api.session_manager.get_session(session_id) is not None:
            expose_api.session_manager.terminate_session(session_id)





def test_a_caller_cannot_execute_another_callers_session(
    monkeypatch, client
):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    session_id = expose_api.session_manager.create_session(
        Config(), None, None, None, None, owner_id="team-a"
    )

    execution_called = False

    async def mock_execute_keyword(session_id, request):
        nonlocal execution_called
        execution_called = True
        return {"status": "executed"}

    monkeypatch.setattr(
        expose_api,
        "_execute_keyword",
        mock_execute_keyword,
    )

    try:
        response = client.post(
            f"/v1/sessions/{session_id}/action",
            headers={"Authorization": "Bearer token-b"},
            json={
                "mode": "keyword",
                "keyword": "Click Element",
                "params": [],
            },
        )

        assert response.status_code == 404
        assert response.json()["detail"] == expose_api.SESSION_NOT_FOUND
        assert execution_called is False
    finally:
        expose_api.session_manager.terminate_session(session_id)




def test_new_session_is_owned_by_authenticated_caller(monkeypatch, client):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    async def mock_execute_keyword(session_id, request):
        return expose_api.ExecutionResponse(
            execution_id="test-execution",
            status=expose_api.STATUS_STARTED,
            data={"result": "launched"},
        )

    monkeypatch.setattr(
        expose_api,
        "_execute_keyword",
        mock_execute_keyword,
    )

    response = client.post(
        "/v1/sessions/start",
        headers={"Authorization": "Bearer token-a"},
        json={},
    )

    assert response.status_code == 200

    session_id = response.json()["session_id"]
    session = expose_api.session_manager.get_session(session_id)

    try:
        assert session is not None
        assert session.owner_id == "team-a"
    finally:
        expose_api.session_manager.terminate_session(session_id)




def test_start_session_returns_429_when_session_limit_is_reached(client, monkeypatch):
    def raise_session_limit(*args, **kwargs):
        raise SessionLimitError("Maximum concurrent sessions reached")

    monkeypatch.setattr(
        expose_api.session_manager,
        "create_session",
        raise_session_limit,
    )

    response = client.post("/v1/sessions/start", json={})

    assert response.status_code == 429
    assert response.json()["detail"] == "Maximum concurrent sessions reached"



@pytest.mark.parametrize(
    ("method", "endpoint", "payload"),
    [
        ("POST", "templates", {"name": "test", "image_base64": "dGVzdA=="}),
        ("PUT", "modules", {}),
        ("PUT", "popup_rules", {}),
        ("PUT", "appium_settings", {"settings": {}}),
        ("POST", "api", {}),
    ],
)
def test_a_caller_cannot_modify_another_callers_session(
    monkeypatch, client, method, endpoint, payload
):
    monkeypatch.setenv(
        http_guard.ENV_API_TOKENS,
        '{"token-a": "team-a", "token-b": "team-b"}',
    )
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)

    session_id = expose_api.session_manager.create_session(
        Config(), None, None, None, None, owner_id="team-a"
    )

    try:
        response = client.request(
            method,
            f"/v1/sessions/{session_id}/{endpoint}",
            headers={"Authorization": "Bearer token-b"},
            json=payload,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == expose_api.SESSION_NOT_FOUND
    finally:
        expose_api.session_manager.terminate_session(session_id)