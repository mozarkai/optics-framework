import asyncio
import json
import threading
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError


@pytest.fixture
def client():
    return TestClient(expose_api.app)


@pytest.fixture(autouse=True)
def _clean_sessions():
    yield
    expose_api.session_manager.terminate_all()
    expose_api.workspace_hashes.clear()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_api_tokens_parses_pairs_and_json(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a==, bob:tok-b==, carol=a:b")
    assert http_guard.api_tokens() == {"alice": "tok-a==", "bob": "tok-b==", "carol": "a:b"}
    assert http_guard.authenticate_token("tok-a==") == "alice"
    assert http_guard.authenticate_token("tok-b==") == "bob"
    assert http_guard.authenticate_token("a:b") == "carol"
    assert http_guard.authenticate_token("nope") is None
    assert http_guard.has_api_auth() is True

    monkeypatch.setenv(http_guard.ENV_API_TOKENS, json.dumps({"carol": "tok-c"}))
    assert http_guard.api_tokens() == {"carol": "tok-c"}
    assert http_guard.authenticate_token("tok-c") == "carol"

    monkeypatch.delenv(http_guard.ENV_API_TOKENS)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "legacy-tok")
    assert http_guard.authenticate_token("legacy-tok") == http_guard.DEFAULT_CALLER_ID
    assert http_guard.has_api_auth() is True


@pytest.mark.parametrize("bad_value", ["no-separator", "alice=", "=tok", "{bad-json", '["a"]', '{"alice": ""}'])
def test_api_tokens_rejects_malformed_values(monkeypatch, bad_value):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, bad_value)
    with pytest.raises(OpticsError) as err:
        http_guard.api_tokens()
    assert err.value.code == Code.E0501


@pytest.mark.parametrize("bad_limit", ["0", "-2", "abc"])
def test_limit_env_vars_reject_non_positive_values(monkeypatch, bad_limit):
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, bad_limit)
    with pytest.raises(OpticsError) as err:
        http_guard.max_sessions()
    assert err.value.code == Code.E0501


def test_per_caller_auth_and_session_isolation(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a,bob=tok-b")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    assert client.get("/health").status_code == 200
    assert client.get("/v1/sessions").status_code == 401
    assert client.get("/v1/sessions", headers=_headers("wrong")).status_code == 401

    alice_resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert alice_resp.status_code == 200
    alice_sid = alice_resp.json()["session_id"]

    bob_resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-b"))
    assert bob_resp.status_code == 200
    bob_sid = bob_resp.json()["session_id"]

    alice_list = client.get("/v1/sessions", headers=_headers("tok-a")).json()["sessions"]
    bob_list = client.get("/v1/sessions", headers=_headers("tok-b")).json()["sessions"]
    assert [s["session_id"] for s in alice_list] == [alice_sid]
    assert [s["session_id"] for s in bob_list] == [bob_sid]
    assert alice_list[0]["owner"] == "alice"

    # Bob cannot read, mutate, or stop Alice's session
    assert client.get(f"/v1/sessions/{alice_sid}/variables", headers=_headers("tok-b")).status_code == 403
    assert client.get(f"/v1/sessions/{alice_sid}/screenshot", headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/action", json={"mode": "keyword", "keyword": "capture_screenshot", "params": []}, headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/templates", json={"name": "btn", "image_base64": "aGVsbG8="}, headers=_headers("tok-b")).status_code == 403
    assert client.put(f"/v1/sessions/{alice_sid}/popup_rules", json={"popup_rules": []}, headers=_headers("tok-b")).status_code == 403
    assert client.put(f"/v1/sessions/{alice_sid}/modules", json={}, headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/api", json={"api": {"collections": {}}}, headers=_headers("tok-b")).status_code == 403
    assert client.delete(f"/v1/sessions/{alice_sid}/stop", headers=_headers("tok-b")).status_code == 403

    # Alice can still access and stop her own session
    assert client.get(f"/v1/sessions/{alice_sid}/variables", headers=_headers("tok-a")).status_code == 200
    assert client.delete(f"/v1/sessions/{alice_sid}/stop", headers=_headers("tok-a")).status_code == 200


def test_per_caller_and_global_session_limits(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a,bob=tok-b,carol=tok-c")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "2")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-a")).status_code == 200
    r_alice2 = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert r_alice2.status_code == 429

    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-b")).status_code == 200
    r_carol = client.post("/v1/sessions/start", json={}, headers=_headers("tok-c"))
    assert r_carol.status_code == 429


def test_idle_session_reaping_skips_busy_sessions_and_frees_idle_ones(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    sid1 = expose_api.session_manager.create_session(Config(), None, None, None, None, owner="alice")
    session1 = expose_api.session_manager.get_session(sid1)
    assert session1 is not None

    # Busy sessions past TTL are NOT reaped while work is active
    session1.begin_activity()
    session1.last_active_at -= 20.0
    assert expose_api.session_manager.reap_idle_sessions(10.0) == []
    assert expose_api.session_manager.get_session(sid1) is not None
    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-a")).status_code == 429

    # Once active work finishes and the session becomes idle past TTL, it is reaped
    session1.end_activity()
    session1.last_active_at -= 20.0
    resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert resp.status_code == 200
    assert resp.json()["session_id"] != sid1
    assert expose_api.session_manager.get_session(sid1) is None


def test_concurrent_session_starts_respect_cap_and_cancellation(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")

    started = threading.Event()
    finish = threading.Event()
    real_create = expose_api.session_manager.create_session

    def slow_create(*args, **kwargs):
        started.set()
        finish.wait(5)
        return real_create(*args, **kwargs)

    async def fake_launch(session_id, request):
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": "driver-1"})

    monkeypatch.setattr(expose_api.session_manager, "create_session", slow_create)
    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    async def run():
        tok = http_guard.current_caller_id.set("alice")
        try:
            req1 = asyncio.ensure_future(expose_api.create_session(expose_api.SessionConfig()))
            await asyncio.to_thread(started.wait, 5)

            # While req1 is constructing in the worker thread, a concurrent start for Alice is rejected
            call_concurrent = expose_api.create_session(expose_api.SessionConfig())
            with pytest.raises(HTTPException) as err:
                await call_concurrent
            assert err.value.status_code == 429

            # Cancelling req1 while its worker thread is still running keeps the slot reserved
            req1.cancel()
            await asyncio.wait([req1], timeout=0.05)
            call_during_cancel = expose_api.create_session(expose_api.SessionConfig())
            with pytest.raises(HTTPException) as err_during_cancel:
                await call_during_cancel
            assert err_during_cancel.value.status_code == 429

            # Once the worker thread finishes and cleanup completes, the slot is free again
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await req1

            res = await expose_api.create_session(expose_api.SessionConfig())
            assert expose_api.session_manager.get_session(res.session_id) is not None
        finally:
            http_guard.current_caller_id.reset(tok)

    asyncio.run(run())
    assert expose_api.session_manager.count_sessions(owner="alice") == 1
