import asyncio
import base64
import pathlib
import threading

import cv2
import numpy as np
import pytest
from appium import webdriver as appium_webdriver
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from selenium.common.exceptions import WebDriverException

from optics_framework.common import execution, expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import TemplateData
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


class _StubActionKeyword:
    def _start_popup_run(self):
        pass


class _StubKeywords:
    action_keyword = _StubActionKeyword()

    def __init__(self, kw_map):
        self.keyword_map = kw_map


def _b64_png(value: int) -> str:
    return base64.b64encode(_png(value)).decode("ascii")


def _install_stub_keywords(monkeypatch, factory):
    monkeypatch.setattr(expose_api, "build_keywords", factory)
    monkeypatch.setattr(execution, "build_keywords", factory)


def test_concurrent_execute_keyword_with_distinct_template_names_stays_isolated(monkeypatch, session):
    async def _run():
        a_paused = asyncio.Event()
        a_resume = asyncio.Event()
        resolved = {}
        orig_put = session.event_queue.put

        async def pause_on_a_start(item):
            await orig_put(item)
            if item.get("message") == "Starting keyword: kw_a" and not a_paused.is_set():
                a_paused.set()
                await a_resume.wait()

        monkeypatch.setattr(session.event_queue, "put", pause_on_a_start)

        def factory(sess, **_kwargs):
            def kw_a():
                path = sess._template_resolver.get_template_path("tpl_a")
                resolved["bytes"] = pathlib.Path(path).read_bytes() if path else None
                return "a_ok"

            return _StubKeywords({"kw_a": kw_a, "kw_b": lambda: "b_ok"})

        _install_stub_keywords(monkeypatch, factory)

        req_a = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_a", params=[], template_images={"tpl_a": _b64_png(10)},
        )
        req_b = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_b", params=[], template_images={"tpl_b": _b64_png(200)},
        )

        task_a = asyncio.create_task(expose_api.execute_keyword(session.session_id, req_a))
        await a_paused.wait()
        resp_b = await expose_api.execute_keyword(session.session_id, req_b)
        assert resp_b.status == expose_api.STATUS_SUCCESS
        a_resume.set()
        resp_a = await task_a
        assert resp_a.status == expose_api.STATUS_SUCCESS
        assert resolved["bytes"] == _png(10)

    asyncio.run(_run())


def test_concurrent_execute_keyword_with_same_template_name_keeps_each_requests_image(monkeypatch, session):
    async def _run():
        loop = asyncio.get_running_loop()
        a_entered_worker = asyncio.Event()
        a_release_worker = threading.Event()
        b_started = asyncio.Event()
        resolved = {}
        orig_put = session.event_queue.put

        async def signal_on_b_start(item):
            await orig_put(item)
            if item.get("message") == "Starting keyword: kw_b":
                b_started.set()

        monkeypatch.setattr(session.event_queue, "put", signal_on_b_start)

        def factory(sess, **_kwargs):
            def kw_a():
                loop.call_soon_threadsafe(a_entered_worker.set)
                assert a_release_worker.wait(timeout=5)
                path = sess._template_resolver.get_template_path("shared_tpl")
                resolved["a_bytes"] = pathlib.Path(path).read_bytes() if path else None
                return "a_ok"

            def kw_b():
                path = sess._template_resolver.get_template_path("shared_tpl")
                resolved["b_bytes"] = pathlib.Path(path).read_bytes() if path else None
                return "b_ok"

            return _StubKeywords({"kw_a": kw_a, "kw_b": kw_b})

        _install_stub_keywords(monkeypatch, factory)

        req_a = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_a", params=[], template_images={"shared_tpl": _b64_png(15)},
        )
        req_b = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_b", params=[], template_images={"shared_tpl": _b64_png(240)},
        )

        task_a = asyncio.create_task(expose_api.execute_keyword(session.session_id, req_a))
        await a_entered_worker.wait()
        task_b = asyncio.create_task(expose_api.execute_keyword(session.session_id, req_b))
        await b_started.wait()
        a_release_worker.set()
        await asyncio.gather(task_a, task_b)

        assert resolved["a_bytes"] == _png(15)
        assert resolved["b_bytes"] == _png(240)

    asyncio.run(_run())


def test_concurrent_execute_keyword_without_template_images_does_not_clear_active_override(monkeypatch, session):
    async def _run():
        a_paused = asyncio.Event()
        a_resume = asyncio.Event()
        resolved = {}
        orig_put = session.event_queue.put

        async def pause_on_a_start(item):
            await orig_put(item)
            if item.get("message") == "Starting keyword: kw_a" and not a_paused.is_set():
                a_paused.set()
                await a_resume.wait()

        monkeypatch.setattr(session.event_queue, "put", pause_on_a_start)

        def factory(sess, **_kwargs):
            def kw_a():
                path = sess._template_resolver.get_template_path("tpl_a")
                resolved["bytes"] = pathlib.Path(path).read_bytes() if path else None
                return "a_ok"

            return _StubKeywords({"kw_a": kw_a, "kw_b": lambda: "b_ok"})

        _install_stub_keywords(monkeypatch, factory)

        req_a = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_a", params=[], template_images={"tpl_a": _b64_png(33)},
        )
        req_b = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_b", params=[], template_images=None,
        )

        task_a = asyncio.create_task(expose_api.execute_keyword(session.session_id, req_a))
        await a_paused.wait()
        resp_b = await expose_api.execute_keyword(session.session_id, req_b)
        assert resp_b.status == expose_api.STATUS_SUCCESS
        a_resume.set()
        await task_a
        assert resolved["bytes"] == _png(33)

    asyncio.run(_run())


def test_early_http_failure_in_concurrent_request_does_not_clear_active_override(monkeypatch, session):
    async def _run():
        loop = asyncio.get_running_loop()
        a_entered_worker = asyncio.Event()
        a_release_worker = threading.Event()
        resolved = {}

        def factory(sess, **_kwargs):
            def kw_a():
                loop.call_soon_threadsafe(a_entered_worker.set)
                assert a_release_worker.wait(timeout=5)
                path = sess._template_resolver.get_template_path("tpl_a")
                resolved["bytes"] = pathlib.Path(path).read_bytes() if path else None
                return "a_ok"

            return _StubKeywords({"kw_a": kw_a})

        _install_stub_keywords(monkeypatch, factory)

        req_a = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="kw_a", params=[], template_images={"tpl_a": _b64_png(77)},
        )
        req_b = expose_api.ExecuteRequest(
            mode=expose_api.MODE_KEYWORD, keyword="nonexistent_kw", params=[], template_images={"tpl_b": _b64_png(88)},
        )

        task_a = asyncio.create_task(expose_api.execute_keyword(session.session_id, req_a))
        await a_entered_worker.wait()
        with pytest.raises(HTTPException) as exc:
            await expose_api.execute_keyword(session.session_id, req_b)
        assert exc.value.status_code == 404
        a_release_worker.set()
        await task_a
        assert resolved["bytes"] == _png(77)

    asyncio.run(_run())


def test_session_template_resolver_preserves_session_override_inline_and_project_fallback(tmp_path, session):
    project_img = tmp_path / "project.png"
    inline_img = tmp_path / "inline.png"
    session_override_img = tmp_path / "session_override.png"
    session.templates = TemplateData()
    session.templates.add_template("shared", str(project_img))
    session.templates.add_template("project_only", str(project_img))
    session.inline_templates["shared"] = str(inline_img)
    session.inline_templates["inline_only"] = str(inline_img)
    session.request_template_overrides["shared"] = str(session_override_img)

    assert session._template_resolver.get_template_path("shared") == str(session_override_img)
    assert session._template_resolver.get_template_path("inline_only") == str(inline_img)
    assert session._template_resolver.get_template_path("project_only") == str(project_img)
    assert session._template_resolver.get_template_path("missing") is None
