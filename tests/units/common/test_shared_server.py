import asyncio
import base64
import threading

import cv2
import numpy as np
import pytest
from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import serve
from tests.units.fake_appium import AppiumServer


@pytest.fixture
def client():
    with TestClient(expose_api.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _clean_sessions():
    yield
    expose_api.session_manager.terminate_all()
    expose_api.workspace_hashes.clear()
    expose_api._starting_sessions.clear()


def _create_owned_session(owner: str = "") -> str:
    return expose_api.session_manager.create_session(Config(), None, None, None, None, owner=owner)


def _appium_start_body() -> dict:
    return {
        "driver_sources": [
            {
                "appium": {
                    "url": "http://appium.test:4723",
                    "capabilities": {"platformName": "Android", "appPackage": "com.example.app"},
                }
            }
        ],
        "elements_sources": [],
    }


@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        ({"Authorization": "Bearer tok-alice"}, 200),
        ({"X-API-Key": "tok-alice"}, 200),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"X-API-Key": "wrong"}, 401),
        ({}, 401),
    ],
    ids=["bearer", "x-api-key", "bad-bearer", "bad-api-key", "missing"],
)
def test_multi_caller_tokens_accept_bearer_and_api_key(monkeypatch, client, headers, expected_status):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice,bob:tok-bob")
    resp = client.get("/v1/keywords", headers=headers)
    assert resp.status_code == expected_status
    if expected_status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_proxy_header_requires_trusted_proxy_or_token(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_PROXY_USER_HEADER, "X-Forwarded-User")
    resp = client.get("/v1/keywords", headers={"X-Forwarded-User": "alice"})
    assert resp.status_code == 500


def test_gateway_token_with_proxy_header_identifies_caller(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "gw-secret")
    monkeypatch.setenv(http_guard.ENV_PROXY_USER_HEADER, "X-Forwarded-User")
    alice_sid = _create_owned_session(owner="alice")

    alice_resp = client.get(
        "/v1/sessions",
        headers={"Authorization": "Bearer gw-secret", "X-Forwarded-User": "alice"},
    )
    bob_resp = client.get(
        "/v1/sessions",
        headers={"Authorization": "Bearer gw-secret", "X-Forwarded-User": "bob"},
    )
    missing_user = client.get(
        "/v1/sessions",
        headers={"Authorization": "Bearer gw-secret"},
    )

    assert alice_resp.status_code == 200
    assert [s["session_id"] for s in alice_resp.json()["sessions"]] == [alice_sid]
    assert bob_resp.status_code == 200
    assert bob_resp.json()["sessions"] == []
    assert missing_user.status_code == 401


def test_trusted_proxy_cidr_allows_proxy_header_and_blocks_untrusted_peer(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_PROXY_USER_HEADER, "X-Forwarded-User")
    monkeypatch.setenv(http_guard.ENV_TRUSTED_PROXIES, "10.0.0.0/8")
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "bob:tok-b")
    alice_sid = _create_owned_session(owner="alice")

    async def call_as(peer_ip: str, user: str, token: str = "") -> tuple[int, dict]:
        messages = []
        headers = [(b"host", b"localhost"), (b"x-forwarded-user", user.encode())]
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/sessions",
            "raw_path": b"/v1/sessions",
            "query_string": b"",
            "headers": headers,
            "client": (peer_ip, 12345),
            "server": ("127.0.0.1", 8000),
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            messages.append(msg)

        await expose_api.app(scope, receive, send)
        status_code = next(m["status"] for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        import json

        return status_code, json.loads(body)

    ok_status, ok_body = asyncio.run(call_as("10.2.3.4", "alice"))
    bad_status, _ = asyncio.run(call_as("192.168.1.50", "alice"))
    spoof_status, spoof_body = asyncio.run(call_as("192.168.1.50", "alice", token="tok-b"))
    assert ok_status == 200
    assert [s["session_id"] for s in ok_body["sessions"]] == [alice_sid]
    assert bad_status == 401
    assert spoof_status == 200
    assert spoof_body["sessions"] == []


@pytest.mark.parametrize(
    ("method", "suffix", "payload"),
    [
        ("GET", "variables", None),
        ("GET", "events", None),
        ("GET", "workspace/stream", None),
        ("POST", "action", {"mode": "keyword", "keyword": "Press Element", "params": ["OK"]}),
        ("POST", "templates", {"name": "btn", "image_base64": "AQID"}),
        ("PUT", "modules", {"modules_csv": "", "elements_csv": ""}),
        ("PUT", "popup_rules", {"popup_rules": []}),
        ("PUT", "appium_settings", {"settings": {}}),
        ("POST", "api", {"collections": {}}),
        ("DELETE", "stop", None),
    ],
)
def test_caller_cannot_access_or_stop_another_callers_session(monkeypatch, client, method, suffix, payload):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-a,bob:tok-b")
    alice_sid = _create_owned_session(owner="alice")

    bob_resp = client.request(
        method,
        f"/v1/sessions/{alice_sid}/{suffix}",
        headers={"Authorization": "Bearer tok-b"},
        json=payload,
    )
    assert bob_resp.status_code == 404
    assert bob_resp.json()["detail"] == expose_api.SESSION_NOT_FOUND
    assert expose_api.session_manager.get_session(alice_sid) is not None


def test_caller_session_limit_isolates_quotas_and_releases_on_stop(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-a,bob:tok-b")
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS_PER_CALLER, "1")
    server = AppiumServer({"new_session": lambda _caps: None, "current_package": "com.example.app"})
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    first = client.post("/v1/sessions/start", headers={"Authorization": "Bearer tok-a"}, json=_appium_start_body())
    second = client.post("/v1/sessions/start", headers={"Authorization": "Bearer tok-a"}, json=_appium_start_body())
    bob_first = client.post("/v1/sessions/start", headers={"Authorization": "Bearer tok-b"}, json=_appium_start_body())

    assert first.status_code == 200
    assert second.status_code == 429
    assert bob_first.status_code == 200

    sid_a = first.json()["session_id"]
    assert client.delete(f"/v1/sessions/{sid_a}/stop", headers={"Authorization": "Bearer tok-a"}).status_code == 200
    after_stop = client.post("/v1/sessions/start", headers={"Authorization": "Bearer tok-a"}, json=_appium_start_body())
    assert after_stop.status_code == 200


def test_concurrent_session_starts_respect_caller_limit(monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS_PER_CALLER, "1")
    opening, release = threading.Event(), threading.Event()

    def slow_new_session(_caps):
        opening.set()
        release.wait(10)

    server = AppiumServer({"new_session": slow_new_session, "current_package": "com.example.app"})
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    async def run_concurrent():
        first_config = expose_api.SessionConfig(**_appium_start_body())
        second_config = expose_api.SessionConfig(**_appium_start_body())
        first = asyncio.ensure_future(expose_api.create_session(first_config))
        await asyncio.to_thread(opening.wait, 10)
        with pytest.raises(expose_api.HTTPException) as err:
            await expose_api.create_session(second_config)
        release.set()
        created = await first
        return created, err.value

    created, rejected = asyncio.run(run_concurrent())
    assert created.session_id in expose_api.session_manager.sessions
    assert rejected.status_code == 429


def test_idle_session_sweep_frees_slot_when_expired(monkeypatch, client):
    clock = [100.0]
    monkeypatch.setattr(http_guard.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(expose_api.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr("optics_framework.common.session_manager.time.monotonic", lambda: clock[0])
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-a")
    monkeypatch.setenv(expose_api.ENV_SESSION_IDLE_S, "30")
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS_PER_CALLER, "1")

    sid = _create_owned_session(owner="alice")
    clock[0] = 135.0
    listed = client.get("/v1/sessions", headers={"Authorization": "Bearer tok-a"})

    assert listed.status_code == 200
    assert listed.json()["sessions"] == []
    assert expose_api.session_manager.get_session(sid) is None


def test_rate_limit_applies_per_caller_and_resets_after_window(monkeypatch, client):
    import time

    base = time.monotonic() + 1000.0
    clock = [base]
    monkeypatch.setattr(http_guard.time, "monotonic", lambda: clock[0])
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-a,bob:tok-b")
    monkeypatch.setenv(http_guard.ENV_RATE_LIMIT_RPM, "2")

    assert client.get("/v1/keywords", headers={"Authorization": "Bearer tok-a"}).status_code == 200
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer tok-a"}).status_code == 200
    blocked = client.get("/v1/keywords", headers={"Authorization": "Bearer tok-a"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer tok-b"}).status_code == 200
    assert client.get("/health").status_code == 200

    clock[0] = base + 65.0
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer tok-a"}).status_code == 200


def test_request_size_limit_rejects_oversized_and_chunked_bodies(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_MAX_REQUEST_BYTES, "128")
    sid = _create_owned_session()

    raw = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    small = {"name": "ok", "image_base64": base64.b64encode(raw).decode("ascii")}
    large = {"name": "big", "image_base64": "A" * 512}

    assert client.post(f"/v1/sessions/{sid}/templates", json=small).status_code == 200
    assert client.post(f"/v1/sessions/{sid}/templates", json=large).status_code == 413

    async def chunked_over_limit() -> int:
        messages = []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": f"/v1/sessions/{sid}/templates",
            "raw_path": f"/v1/sessions/{sid}/templates".encode(),
            "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"transfer-encoding", b"chunked")],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        chunks = [
            {"type": "http.request", "body": b"a" * 80, "more_body": True},
            {"type": "http.request", "body": b"b" * 80, "more_body": False},
        ]

        async def receive():
            return chunks.pop(0) if chunks else {"type": "http.disconnect"}

        async def send(msg):
            messages.append(msg)

        await expose_api.app(scope, receive, send)
        return next(m["status"] for m in messages if m["type"] == "http.response.start")

    assert asyncio.run(chunked_over_limit()) == 413


def test_serve_skips_exposure_warning_with_multi_caller_auth_and_rejects_bad_config(monkeypatch):
    warnings = []
    monkeypatch.setattr(serve, "warn_if_exposed", lambda server, host: warnings.append((server, host)))
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *args, **kwargs: None)

    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-a")
    serve.run_uvicorn_server(host="0.0.0.0", port=8000)
    assert warnings == []

    monkeypatch.delenv(http_guard.ENV_API_TOKENS)
    serve.run_uvicorn_server(host="0.0.0.0", port=8000)
    assert warnings == [("optics serve", "0.0.0.0")]

    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "malformed-without-colon")
    with pytest.raises(OpticsError) as err:
        serve.run_uvicorn_server(host="127.0.0.1", port=8000)
    assert err.value.code == Code.E0501
