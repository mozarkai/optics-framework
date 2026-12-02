import asyncio
import base64
import pathlib
import threading
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
from appium import webdriver as appium_webdriver
from appium.webdriver.mobilecommand import MobileCommand
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from selenium.common.exceptions import WebDriverException

from optics_framework.common import expose_api, http_guard, session_store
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


def _png(value: int) -> bytes:
    return cv2.imencode(".png", np.full((2, 2, 3), value, np.uint8))[1].tobytes()


@pytest.mark.parametrize(("first", "second"), [("Pay Now!", "Pay Now?"), ("login button", "login_button"), ("_logo", "logo")])
def test_two_uploaded_templates_whose_names_sanitize_alike_keep_their_own_images(client, session, first, second):
    for name, value in ((first, 0), (second, 255)):
        payload = {"name": name, "image_base64": base64.b64encode(_png(value)).decode("ascii")}
        assert client.post(f"/v1/sessions/{session.session_id}/templates", json=payload).status_code == 200

    assert pathlib.Path(session.inline_templates[first]).read_bytes() == _png(0)
    assert pathlib.Path(session.inline_templates[second]).read_bytes() == _png(255)


def test_uploading_a_template_again_under_the_same_name_replaces_it(client, session):
    for value in (0, 255):
        payload = {"name": "Pay Now!", "image_base64": base64.b64encode(_png(value)).decode("ascii")}
        assert client.post(f"/v1/sessions/{session.session_id}/templates", json=payload).status_code == 200

    assert len(list(pathlib.Path(session._session_dir).glob("*.png"))) == 1
    assert pathlib.Path(session.inline_templates["Pay Now!"]).read_bytes() == _png(255)


def test_request_templates_whose_names_sanitize_alike_keep_their_own_images(session):
    images = {"Pay Now!": base64.b64encode(_png(0)).decode("ascii"), "Pay Now?": base64.b64encode(_png(255)).decode("ascii")}

    temp_dirs = asyncio.run(expose_api._setup_request_template_overrides(session, images))
    try:
        assert pathlib.Path(session.request_template_overrides["Pay Now!"]).read_bytes() == _png(0)
        assert pathlib.Path(session.request_template_overrides["Pay Now?"]).read_bytes() == _png(255)
    finally:
        for temp_dir in temp_dirs:
            expose_api.shutil.rmtree(temp_dir, ignore_errors=True)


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



@pytest.mark.parametrize(("allowed", "host", "status"), [
    ("api.example.com", "api.example.com:8000", 200),
    ("*.example.com", "api.example.com", 200),
    ("*.example.com", "example.org", 421),
], ids=["exact_host", "wildcard_host", "other_host"])
def test_the_server_answers_only_the_allowed_host_patterns(monkeypatch, client, allowed, host, status):
    monkeypatch.setenv(http_guard.ENV_ALLOWED_HOSTS, allowed)
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    assert client.get("/health", headers={"Host": host}).status_code == status


@pytest.mark.parametrize("allowed", ["*", "*.com", "*com", "api.example.com,*.org"])
def test_a_wildcard_allowed_host_without_a_domain_stops_the_server_at_startup(monkeypatch, allowed):
    monkeypatch.setenv(http_guard.ENV_ALLOWED_HOSTS, allowed)
    app = FastAPI()
    with pytest.raises(OpticsError) as err:
        http_guard.add_http_guards(app)
    assert err.value.code == Code.E0501


def test_the_rest_guards_expose_no_response_header(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_CORS_ORIGINS, "https://app.example.com")
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    app = FastAPI()
    app.get("/health")(lambda: {})
    http_guard.add_http_guards(app)
    response = TestClient(app).get("/health", headers={"Origin": "https://app.example.com"})
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-expose-headers" not in response.headers

def test_a_new_session_has_no_variables(client, session):
    resp = client.get(f"/v1/sessions/{session.session_id}/variables")
    assert resp.status_code == 200
    assert resp.json()["variables"] == {}


@pytest.mark.parametrize("recovered", [True, False], ids=["retry", "explicit stop"])
def test_detached_appium_session_retries_or_discards_an_unavailable_backend(monkeypatch, recovered):
    backend = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", backend.remote)
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.delenv("OPTICS_SESSION_STORE", raising=False)
    monkeypatch.delenv("OPTICS_SESSION_TRANSFER_KEY", raising=False)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example"}}
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}], "elements_sources": []})
        started.raise_for_status()
        path = f"/v1/sessions/{started.json()['session_id']}"
        assert client.post(f"{path}/export").status_code == 403
        assert client.post(f"{path}/migrate").json()["status"] == "detached"
        backend.answers["get_window_size"] = WebDriverException("backend is temporarily unavailable")
        assert client.get(f"{path}/driver-id").status_code == 502
        assert (backend.sessions, backend.commands("quit")) == (1, [])
        if recovered:
            del backend.answers["get_window_size"]
            assert client.get(f"{path}/driver-id").json()["data"]["result"] == started.json()["driver_id"]
        assert client.delete(f"{path}/stop").json()["status"] == "terminated"
        assert client.get(f"{path}/driver-id").status_code == 404
    assert backend.commands("quit") == ([("quit",)] if recovered else [])


@pytest.mark.asyncio
async def test_disconnected_keyword_holds_the_session_until_its_driver_returns(monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def window_size():
        started.set()
        if not finish.wait(10):
            raise TimeoutError("driver command was never released")
        return {"width": 100, "height": 200}

    backend = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", backend.remote)
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.delenv("OPTICS_SESSION_STORE", raising=False)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example"}}
    async with expose_api.app.router.lifespan_context(expose_api.app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=expose_api.app), base_url="http://testserver"
    ) as client:
        opened = await client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}]})
        path = f"/v1/sessions/{opened.raise_for_status().json()['session_id']}"
        backend.answers["get_window_size"] = window_size
        action = asyncio.create_task(client.post(f"{path}/action", json={"mode": "keyword", "keyword": "Launch App"}))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            action.cancel()
            assert (await client.post(f"{path}/migrate")).status_code == 409
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await action
        assert (await client.post(f"{path}/migrate")).json()["status"] == "detached"
        (await client.delete(f"{path}/stop")).raise_for_status()


def test_handoff_requires_the_backend_to_confirm_its_original_device(monkeypatch):
    backend = AppiumServer(device={"appium:udid": "phone-1"})
    monkeypatch.setattr(appium_webdriver, "Remote", backend.remote)
    monkeypatch.delenv("OPTICS_SESSION_STORE", raising=False)
    monkeypatch.setenv("OPTICS_API_TOKEN", "test-client")
    monkeypatch.delenv("OPTICS_SESSION_TRANSFER_KEY", raising=False)
    appium = {"url": "http://user:password@appium.test:4723", "capabilities": {
        "platformName": "Android", "appPackage": "com.example", "udid": "phone-1",
    }}
    with TestClient(expose_api.app, headers={"Authorization": "Bearer test-client"}) as client:
        opened = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}]}).raise_for_status().json()
        path = f"/v1/sessions/{opened['session_id']}"
        monkeypatch.setenv("OPTICS_SESSION_TRANSFER_KEY", "deployment-key")
        binding = client.post(f"{path}/export").raise_for_status().json()["snapshot"]["state"]["driver"]
        assert binding["device_id"] == "phone-1"
        assert appium["url"] not in str(binding)
        client.post(f"{path}/migrate").raise_for_status()

        for capabilities in ({}, {"udid": "phone-2"}):
            backend.answers[MobileCommand.GET_SESSION] = {"value": {"capabilities": capabilities}}
            refused = client.get(f"{path}/driver-id")
            assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "E0108")
        backend.answers[MobileCommand.GET_SESSION] = {"value": {"capabilities": {"udid": "phone-1"}}}
        assert client.get(f"{path}/driver-id").json()["data"]["result"] == opened["driver_id"]
        assert backend.sessions == 1
        client.post(f"{path}/migrate").raise_for_status()
        monkeypatch.setenv("OPTICS_SESSION_TRANSFER_KEY", "rotated-deployment-key")
        rotated = client.post(f"{path}/export").raise_for_status().json()["snapshot"]["state"]["driver"]
        assert rotated["endpoint"] != binding["endpoint"]
        assert "local_endpoint" not in rotated


@pytest.mark.asyncio
async def test_cancelling_start_during_storage_leaves_no_orphan(monkeypatch, tmp_path):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv("OPTICS_SESSION_STORE", str(tmp_path / "sessions.db"))
    storing, finish = threading.Event(), threading.Event()
    created = []
    async with expose_api.app.router.lifespan_context(expose_api.app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=expose_api.app), base_url="http://testserver"
    ) as client:
        store = expose_api.session_manager.shared.store
        add = store.add

        def delayed_add(sid, recipe, state):
            created.append(sid)
            storing.set()
            if not finish.wait(10):
                raise TimeoutError("insertion was never released")
            add(sid, recipe, state)

        monkeypatch.setattr(store, "add", delayed_add)
        config = {"driver_sources": [{"appium": {"capabilities": {"platformName": "Android"}}}]}
        request = asyncio.create_task(client.post("/v1/sessions/start", json=config))
        try:
            assert await asyncio.to_thread(storing.wait, 5)
            request.cancel()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not store.exists(created[0])
        assert expose_api.session_manager.get_session(created[0]) is None


def test_stop_losing_its_lease_leaves_the_other_workers_backend_alive(monkeypatch):
    backend = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", backend.remote)
    monkeypatch.delenv("OPTICS_SESSION_STORE", raising=False)
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example"}}
    with TestClient(expose_api.app) as client:
        opened = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}]}).raise_for_status().json()
        sid = opened["session_id"]
        path = f"/v1/sessions/{sid}"
        client.post(f"{path}/migrate").raise_for_status()
        store = expose_api.session_manager.shared.store

        def takeover_before_probe_returns():
            now = session_store.time.time() + store.lease_s + 1
            monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: now))
            taken, _ = store.take(sid, "other-worker")
            assert taken is session_store.Take.TAKEN
            return {"width": 100, "height": 200}

        backend.answers["get_window_size"] = takeover_before_probe_returns
        refused = client.delete(f"{path}/stop")
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "E0107")
        assert store.exists(sid)
        assert backend.commands("quit") == []
        del backend.answers["get_window_size"]
        store.give_back(sid, "other-worker", None)
        client.delete(f"{path}/stop").raise_for_status()
        assert backend.commands("quit") == [("quit",)]


@pytest.mark.asyncio
async def test_an_interrupted_overwrite_leaves_the_last_complete_template(monkeypatch, tmp_path):
    backend = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", backend.remote)
    monkeypatch.setenv("OPTICS_SESSION_STORE", str(tmp_path / "store.db"))
    monkeypatch.setenv("OPTICS_SESSION_TRANSFER_KEY", "test-deployment")
    monkeypatch.setenv("OPTICS_API_TOKEN", "test-client")
    staged, finish = threading.Event(), threading.Event()

    def interrupted_replace(_source, _target):
        staged.set()
        if not finish.wait(timeout=10):
            raise TimeoutError("template checkpoint did not finish")
        raise OSError("staging volume disconnected")

    def template(shade):
        data = cv2.imencode(".png", np.full((2, 2, 3), shade, np.uint8))[1]
        return {"name": "screen", "image_base64": base64.b64encode(data).decode()}

    async with expose_api.app.router.lifespan_context(expose_api.app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=expose_api.app, raise_app_exceptions=False), base_url="http://testserver",
        headers={"Authorization": "Bearer test-client"},
    ) as client:
        appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example"}}
        started = await client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}]})
        path = f"/v1/sessions/{started.raise_for_status().json()['session_id']}"
        original = template(0)
        (await client.post(f"{path}/templates", json=original)).raise_for_status()
        monkeypatch.setattr(expose_api.os, "replace", interrupted_replace)
        overwrite = asyncio.create_task(client.post(f"{path}/templates", json=template(255)))
        try:
            assert await asyncio.to_thread(staged.wait, 5)
            (await client.get(f"{path}/variables")).raise_for_status()
        finally:
            finish.set()
        assert (await overwrite).status_code == 500
        snapshot = (await client.post(f"{path}/export")).raise_for_status().json()["snapshot"]
        assert snapshot["state"]["templates"]["screen"]["data"] == original["image_base64"]
        (await client.delete(f"{path}/stop")).raise_for_status()
