import asyncio
import base64
import json
import pathlib
import threading
from urllib.parse import urlsplit

import cv2
import numpy as np
import pytest
import yaml
from appium import webdriver as appium_webdriver
from fastapi import HTTPException
from fastapi.testclient import TestClient
from selenium.common.exceptions import WebDriverException

from optics_framework.api.verifier import Verifier
from optics_framework.common import expose_api, http_guard, session_manager
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.appium import Appium
from optics_framework.common.logging_config import register_secret, use_secrets
from optics_framework.common.models import ElementData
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


def test_a_session_whose_app_does_not_close_is_still_stopped(client):
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    resp = client.delete(f"/v1/sessions/{session_id}/stop")
    assert (resp.status_code, resp.json()["status"]) == (200, "terminated")
    assert expose_api.session_manager.get_session(session_id) is None


def test_a_helper_module_of_a_driver_is_not_a_driver(client):
    before = set(expose_api.session_manager.sessions)
    start = {"driver_sources": [{"playwright_locator": {"capabilities": {"app": "/bin/sh"}}}]}
    response = client.post("/v1/sessions/start", json=start)
    assert (response.status_code, response.json()["detail"]["code"]) == (500, str(Code.E0603))
    assert set(expose_api.session_manager.sessions) == before


@pytest.mark.parametrize(
    ("llm_model", "failure_type"),
    [(None, "model"), ("test-model", "key")],
    ids=["missing-model", "missing-api-key"],
)
def test_a_session_with_an_unavailable_self_heal_model_fails_during_startup(
    client, monkeypatch, llm_model, failure_type
):
    pytest.importorskip("openai", reason="the OpenAI provider extra is required")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPTICS_LLM_MODEL", raising=False)
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    terminated_drivers = []
    original_terminate = Appium.terminate

    def track_terminate(driver, *args, **kwargs):
        terminated_drivers.append(driver)
        return original_terminate(driver, *args, **kwargs)

    monkeypatch.setattr(Appium, "terminate", track_terminate)
    config = {
        "driver_sources": [{"appium": {
            "url": "http://appium.test:4723",
            "capabilities": {"platformName": "Android"},
        }}],
        "ai_self_heal": True,
        "llm_provider": "openai",
        "llm_model": llm_model,
    }
    before = set(expose_api.session_manager.sessions)

    response = client.post("/v1/sessions/start", json=config)
    payload = response.json()["detail"]
    assert response.status_code == 500
    assert payload["code"] == str(Code.E0603)
    assert "provider and model settings" in payload["hint"]
    if failure_type == "model":
        assert "capabilities.model" in payload["message"]
    else:
        assert "no API key" in payload["message"]
    assert set(expose_api.session_manager.sessions) == before
    assert len(terminated_drivers) == 1


def test_a_session_with_self_heal_on_stops_and_leaves_the_server(client, monkeypatch):
    pytest.importorskip("openai", reason="the OpenAI provider extra is required")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    config = {
        "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}}],
        "elements_sources": [],
        "ai_self_heal": True,
        "llm_provider": "openai",
        "llm_model": "test-model",
    }

    started = client.post("/v1/sessions/start", json=config)
    session_id = started.json()["session_id"]
    stopped = client.delete(f"/v1/sessions/{session_id}/stop")

    assert started.status_code == 200
    assert (stopped.status_code, stopped.json()["status"]) == (200, "terminated")
    assert expose_api.session_manager.get_session(session_id) is None
    assert server.commands("quit") == [("quit",)]


@pytest.mark.parametrize(("engine", "status"), [("openai", 200), ("gemini", 400)],
                         ids=["the session's LLM", "an engine the session does not enable"])
def test_a_served_session_takes_a_decision_model_only_from_its_own_llm(client, monkeypatch, engine, status):
    pytest.importorskip("openai", reason="the OpenAI provider extra is required")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer().remote)
    config = {
        "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}}],
        "elements_sources": [],
        "ai_self_heal": True,
        "llm_provider": "openai",
        "llm_model": "large-model",
        "decision_models": {"features": {"recording_cleanup": {"engine": engine, "model": "small-model"}}},
    }

    started = client.post("/v1/sessions/start", json=config)
    if started.status_code == 200:
        client.delete(f"/v1/sessions/{started.json()['session_id']}/stop")

    assert started.status_code == status, started.text
    if status == 400:
        assert started.json()["detail"]["code"] == "E0501"
        assert "decision_models.features.recording_cleanup.engine" in started.json()["detail"]["message"]


@pytest.mark.parametrize(("cancelled", "error"), [(False, HTTPException), (True, asyncio.CancelledError)],
                         ids=["its app does not come to the front", "its request is cancelled while its driver opens"])
def test_a_session_that_does_not_start_ends_its_driver(monkeypatch, cancelled, error):
    opening, opened = threading.Event(), threading.Event()

    def new_session(_capabilities):
        opening.set()
        opened.wait(10)
    server = AppiumServer({"new_session": new_session, "current_package": "com.android.launcher",
                           "activate_app": WebDriverException("the app did not open")})
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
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


@pytest.mark.parametrize(("params", "activated"), [
    ({"event_name": "opened"}, "com.example.app"),
    ({}, "com.example.app"),
    ({"app_identifier": "None"}, "None"),
], ids=["an omitted app takes its default", "no params at all", "an app the caller named None"])
def test_a_named_call_leaves_the_params_it_omits_unset(monkeypatch, params, activated):
    server = AppiumServer()
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android", "appPackage": "com.example.app"}}

    async def launch():
        started = await expose_api.create_session(
            expose_api.SessionConfig(driver_sources=[{"appium": appium}], elements_sources=[]))
        try:
            request = expose_api.ExecuteRequest(mode=expose_api.MODE_KEYWORD, keyword="launch_app", params=params)
            await expose_api.execute_keyword(started.session_id, request)
        finally:
            expose_api.session_manager.terminate_session(started.session_id)
    asyncio.run(launch())
    assert server.commands("activate_app") == [("activate_app", activated)]


_API_C1 = {"collections": {"c1": {"name": "C1", "base_url": "http://x"}}}
_API_C2 = {"collections": {"c2": {"name": "C2", "base_url": "http://y"}}}


@pytest.mark.parametrize(
    "body",
    [
        {"apis": []},
        {"apis": ["users"], "other": 1},
        {"collections": {"c1": {"name": "C1", "base_url": "http://x", "global_headers": {"X-Tenant": "eu", "x-tenant": "us"}}}},
    ],
    ids=["api_section_not_a_mapping", "an_api_key_holding_data_only", "a_global_header_in_two_cases_at_the_top_level"],
)
def test_add_session_api_invalid_data_returns_400(client, session, body):
    resp = client.post(f"/v1/sessions/{session.session_id}/api", json=body)
    assert (resp.status_code, resp.json()["detail"]["code"]) == (400, "E0501")


@pytest.mark.parametrize(
    ("body", "collections"),
    [
        ({"api": _API_C1}, {"c1"}),
        ({"apis": _API_C1}, {"c1"}),
        ({"apis": ["users"], "api": _API_C1}, {"c1"}),
        ({**_API_C1, "apis": ["users"]}, {"c1"}),
        ({"api": _API_C1, "apis": _API_C2}, {"c1", "c2"}),
    ],
    ids=["api", "apis", "a_list_under_apis_beside_the_api_key", "a_list_under_apis_beside_top_level_collections", "definitions_under_two_keys"],
)
def test_add_session_api_reads_every_key_an_api_file_is_found_by(client, session, body, collections):
    resp = client.post(f"/v1/sessions/{session.session_id}/api", json=body)
    assert (resp.status_code, set(session.apis.collections)) == (204, collections)


@pytest.mark.parametrize(("name", "status"), [("my_btn", 200), ("a/b", 400), ("..", 400)])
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


def test_two_uploaded_templates_whose_names_sanitize_alike_keep_their_own_images(client, session):
    first, second = "Pay Now!", "Pay Now?"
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


def test_a_session_keeps_at_most_64_templates(client, session):
    payload = {"name": "btn", "image_base64": base64.b64encode(_png(0)).decode("ascii")}
    for i in range(64):
        assert client.post(f"/v1/sessions/{session.session_id}/templates",
                           json={**payload, "name": f"btn{i}"}).status_code == 200

    # A 65th new name is refused; overwriting one already held still works.
    assert client.post(f"/v1/sessions/{session.session_id}/templates",
                       json={**payload, "name": "btn64"}).status_code == 400
    assert client.post(f"/v1/sessions/{session.session_id}/templates",
                       json={**payload, "name": "btn0"}).status_code == 200


def test_an_oversized_template_is_refused_before_it_is_decoded(client, session):
    payload = {"name": "huge", "image_base64": "A" * (expose_api.MAX_TEMPLATE_BYTES * 4 // 3 + 1024)}
    resp = client.post(f"/v1/sessions/{session.session_id}/templates", json=payload)

    assert resp.status_code == 400
    # The size refusal, not the invalid-image one the NUL bytes would also earn.
    assert "at most 7 MiB" in resp.json()["detail"]
    assert session.inline_templates == {}


def test_a_recording_replacing_a_template_removes_the_displaced_image(client, session):
    payload = {"name": "clip.wav", "image_base64": base64.b64encode(_png(0)).decode("ascii")}
    assert client.post(f"/v1/sessions/{session.session_id}/templates", json=payload).status_code == 200
    png_path = pathlib.Path(session.inline_templates["clip.wav"])

    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00" * 800)
    recording = {"name": "clip.wav", "audio_base64": base64.b64encode(buffer.getvalue()).decode("ascii")}
    assert client.post(f"/v1/sessions/{session.session_id}/recordings", json=recording).status_code == 200

    assert not png_path.exists()
    assert session.inline_templates["clip.wav"].endswith(".wav")


def test_a_refused_request_template_leaves_no_override_behind(session):
    images = {
        "good": base64.b64encode(_png(0)).decode("ascii"),
        "huge": "A" * (expose_api.MAX_TEMPLATE_BYTES * 4 // 3 + 1024),
    }

    pending = expose_api._setup_request_template_overrides(session, images)
    with pytest.raises(HTTPException):
        asyncio.run(pending)

    assert session.request_template_overrides == {}


def test_a_refused_setup_does_not_remove_a_newer_requests_override(session, monkeypatch):
    real_decode = expose_api._decode_template_base64
    calls = 0

    def decode_then_replace(value):
        nonlocal calls
        calls += 1
        if calls == 2:
            # A second, overlapping request installs its own override for the same name.
            session.request_template_overrides["good"] = "newer.png"
            raise ValueError("refused")
        return real_decode(value)

    monkeypatch.setattr(expose_api, "_decode_template_base64", decode_then_replace)
    images = {
        "good": base64.b64encode(_png(0)).decode("ascii"),
        "other": base64.b64encode(_png(1)).decode("ascii"),
    }
    pending = expose_api._setup_request_template_overrides(session, images)
    with pytest.raises(HTTPException):
        asyncio.run(pending)

    assert session.request_template_overrides == {"good": "newer.png"}


def test_a_session_csv_past_the_row_cap_is_refused():
    text = "module_name,module_step\n" + "M,Press Element\n" * (expose_api.MAX_CSV_ROWS + 1)

    with pytest.raises(OpticsError) as err:
        expose_api._request_rows(text, "modules_csv")

    assert err.value.code == Code.E0501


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
    ("s3cret", None, "/livez", 200),
    ("s3cret", None, "/readyz", 200),
], ids=["no token set", "no credential", "wrong token", "wrong scheme", "right token", "health check", "liveness probe",
        "readiness probe"])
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


@pytest.mark.parametrize(("variable", "value"), [
    (http_guard.ENV_ALLOWED_HOSTS, "*"),
    (http_guard.ENV_ALLOWED_HOSTS, "*.com"),
    (http_guard.ENV_ALLOWED_HOSTS, "api.example.com,*.org"),
    (http_guard.ENV_CORS_ORIGINS, "*"),
    (http_guard.ENV_MAX_REQUEST_BODY_BYTES, "0"),
])
def test_a_refused_guard_variable_stops_the_server_at_startup(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    monkeypatch.setattr(expose_api.app, "middleware_stack", None)  # as in a new process: its first call builds it
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message["type"])

    startup = expose_api.app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)
    with pytest.raises(OpticsError) as err:
        asyncio.run(startup)
    assert err.value.code == Code.E0501
    # uvicorn stops on this message; on a bare raise it takes the app for one without a lifespan and serves on
    assert sent == ["lifespan.startup.failed"]


def test_workspace_stream_emits_masked_source_string_and_deduplicates_timestamps(monkeypatch, session):
    session.elements = ElementData()
    register_secret(session.elements.secrets, "token", "tok-secret-99")
    use_secrets(set())
    captures = iter([
        {"page_source": "<screen token='tok-secret-99'>home</screen>", "timestamp": "t1"},
        {"page_source": "<screen token='tok-secret-99'>home</screen>", "timestamp": "t2"},
        {"page_source": "<screen token='tok-secret-99'>next</screen>", "timestamp": "t3"},
    ])
    calls = 0

    class _FakeVerifier:
        def _safe_capture_screenshot_np(self):
            return None

        def _collect_interactive_elements(self, _filter_config, _screenshot_np):
            return [{"name": "btn"}]

        def capture_pagesource(self):
            nonlocal calls
            calls += 1
            return next(captures)

    monkeypatch.setattr(
        session.optics,
        "build",
        lambda cls: _FakeVerifier() if cls is Verifier else None,
    )

    async def collect_two():
        gen = expose_api.workspace_generator(session, interval_seconds=0, include_source=True)
        try:
            first = json.loads((await gen.__anext__())["data"])
            second = json.loads((await gen.__anext__())["data"])
            return first, second
        finally:
            await gen.aclose()

    try:
        first, second = asyncio.run(collect_two())
    finally:
        use_secrets(set())
    assert calls == 3
    assert first[expose_api.KEY_SOURCE] == "<screen token='****'>home</screen>"
    assert second[expose_api.KEY_SOURCE] == "<screen token='****'>next</screen>"


def test_a_full_server_refuses_new_sessions_until_one_ends(monkeypatch, client, session):
    monkeypatch.setattr(expose_api.session_manager, "limit", 1)

    assert (client.get("/readyz").status_code, client.get("/readyz").json()) == (503, {"status": "full"})
    resp = client.post("/v1/sessions/start", json={})
    assert (resp.status_code, resp.headers["Retry-After"]) == (503, "5")
    assert "OPTICS_MAX_SESSIONS" in resp.json()["detail"]
    assert set(expose_api.session_manager.sessions) == {session.session_id}

    client.delete(f"/v1/sessions/{session.session_id}/stop")
    assert (client.get("/readyz").status_code, client.get("/readyz").json()) == (200, {"status": "ready"})


def test_a_session_still_opening_holds_its_place_and_gives_it_back_when_it_fails(monkeypatch, client):
    monkeypatch.setattr(expose_api.session_manager, "limit", 1)
    seen_while_opening = []

    def opening(*_args):
        seen_while_opening.append((client.get("/readyz").json(),
                                   client.post("/v1/sessions/start", json={}).status_code))
        raise RuntimeError("the driver did not start")

    monkeypatch.setattr(session_manager, "Session", opening)

    resp = client.post("/v1/sessions/start", json={})

    assert resp.status_code != 503
    assert seen_while_opening == [({"status": "full"}, 503)]
    assert client.get("/readyz").json() == {"status": "ready"}


def test_a_shutdown_during_an_app_launch_quits_the_driver_that_opens_late(monkeypatch):
    server = AppiumServer({"current_package": "in.app"})
    opening, release = threading.Event(), threading.Event()

    def slow_remote(*args, **kwargs):
        opening.set()
        release.wait(10)
        return server.remote(*args, **kwargs)

    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    monkeypatch.setattr(appium_webdriver, "Remote", slow_remote)
    terminating = threading.Event()
    terminate_all = expose_api.session_manager.terminate_all

    def noted_terminate_all():
        terminating.set()
        terminate_all()

    monkeypatch.setattr(expose_api.session_manager, "terminate_all", noted_terminate_all)
    client = TestClient(expose_api.app)
    client.__enter__()
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}
    start = threading.Thread(target=client.post, args=("/v1/sessions/start",),
                             kwargs={"json": {"driver_sources": [{"appium": appium}], "elements_sources": []}})
    start.start()
    assert opening.wait(10)
    shutdown = threading.Thread(target=client.__exit__, args=(None, None, None))
    shutdown.start()
    terminating.wait(1)  # a shutdown that does not wait for the launch ends the sessions before it opens

    release.set()
    for thread in (start, shutdown):
        thread.join(10)

    assert server.commands("quit")
    assert expose_api.session_manager.sessions == {}


def test_a_session_that_finishes_opening_after_shutdown_is_ended_too(monkeypatch, client):
    build = session_manager.Session

    def opening_across_shutdown(*args):
        session = build(*args)
        expose_api.session_manager.terminate_all()
        return session

    monkeypatch.setattr(session_manager, "Session", opening_across_shutdown)

    resp = client.post("/v1/sessions/start", json={})

    assert resp.status_code != 200
    assert expose_api.session_manager.sessions == {}


def test_a_draining_server_refuses_new_sessions_and_keeps_open_ones(monkeypatch, client, session):
    monkeypatch.setattr(expose_api.server_state, "draining", True)

    assert (client.get("/readyz").status_code, client.get("/readyz").json()) == (503, {"status": "draining"})
    resp = client.post("/v1/sessions/start", json={})
    assert (resp.status_code, resp.headers["Retry-After"]) == (503, "5")
    assert client.get(f"/v1/sessions/{session.session_id}/variables").status_code == 200
    assert client.get("/livez").json() == {"status": "alive"}


def _healthcheck_path(service: str) -> str:
    compose = yaml.safe_load((pathlib.Path(__file__).parents[3] / "Docker" / "docker-compose.yml").read_text())
    command = compose["services"][service]["healthcheck"]["test"]
    return urlsplit(next(part for part in command if part.startswith("http"))).path


# Only the images that install this repository's wheel: app and mcp install the release their Dockerfiles pin.
@pytest.mark.parametrize("service", ["dev"])
def test_an_api_container_turns_unhealthy_while_its_server_drains(monkeypatch, client, service):
    """The healthcheck runs ``curl -f``, which fails on any status of 400 or more."""
    path = _healthcheck_path(service)
    healthy = client.get(path).status_code
    monkeypatch.setattr(expose_api.server_state, "draining", True)

    assert (healthy, client.get(path).status_code >= 400) == (200, True)


def test_app_lifespan_enforces_max_sessions_env_without_serve_wrapper(monkeypatch):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "1")
    monkeypatch.setattr(expose_api.session_manager, "limit", 0)
    with TestClient(expose_api.app) as live_client:
        session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
        try:
            assert (live_client.get("/readyz").status_code, live_client.get("/readyz").json()) == (503, {"status": "full"})
            assert live_client.post("/v1/sessions/start", json={}).status_code == 503
        finally:
            expose_api.session_manager.terminate_session(session_id)


def test_concurrent_workspace_snapshots_for_one_session_do_not_overlap(monkeypatch, session):
    active = 0
    max_active = 0
    calls = 0
    count_lock = threading.Lock()
    first_entered = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()

    class _SlowVerifier:
        def _safe_capture_screenshot_np(self):
            nonlocal active, max_active
            with count_lock:
                active += 1
                max_active = max(max_active, active)
            first_entered.set()
            release_first.wait(timeout=2)
            return None

        def _collect_interactive_elements(self, _filter_config, _screenshot_np):
            nonlocal active
            with count_lock:
                active -= 1
            return [{"name": "btn"}]

    real_on_device = session.on_device

    def track_on_device(fn, *args, **kwargs):
        nonlocal calls
        with count_lock:
            calls += 1
            if calls == 2:
                second_started.set()
        return real_on_device(fn, *args, **kwargs)

    monkeypatch.setattr(session, "on_device", track_on_device)
    monkeypatch.setattr(
        session.optics,
        "build",
        lambda cls: _SlowVerifier() if cls is Verifier else None,
    )

    async def gather_both():
        first = asyncio.create_task(expose_api._gather_workspace_data(session))
        await asyncio.to_thread(first_entered.wait, 2)
        second = asyncio.create_task(expose_api._gather_workspace_data(session))
        await asyncio.to_thread(second_started.wait, 2)
        release_first.set()
        return await asyncio.gather(first, second)

    results = asyncio.run(gather_both())
    assert max_active == 1
    assert [r[expose_api.KEY_ELEMENTS] for r in results] == [[{"name": "btn"}], [{"name": "btn"}]]
