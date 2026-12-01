import json
import pytest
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
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a==, bob:tok-b:1")
    assert http_guard.api_tokens() == {"alice": "tok-a==", "bob": "tok-b:1"}
    assert http_guard.authenticate_token("tok-a==") == "alice"
    assert http_guard.authenticate_token("tok-b:1") == "bob"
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

    async def fake_launch(session_id, request):
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})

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

    async def fake_launch(session_id, request):
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-a")).status_code == 200
    # Alice hits per-caller limit (1)
    r_alice2 = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert r_alice2.status_code == 429

    # Bob can still create 1 session (total = 2)
    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-b")).status_code == 200
    # Carol hits global limit (2)
    r_carol = client.post("/v1/sessions/start", json={}, headers=_headers("tok-c"))
    assert r_carol.status_code == 429


def test_idle_session_reaping_frees_capacity(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")

    async def fake_launch(session_id, request):
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    sid1 = expose_api.session_manager.create_session(Config(), None, None, None, None, owner="alice")
    session1 = expose_api.session_manager.get_session(sid1)
    assert session1 is not None
    # Simulate an idle session older than TTL
    session1.last_active_at -= 20.0

    resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert resp.status_code == 200
    sid2 = resp.json()["session_id"]
    assert sid2 != sid1
    assert expose_api.session_manager.get_session(sid1) is None
