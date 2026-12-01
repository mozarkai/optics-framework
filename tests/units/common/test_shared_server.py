"""Shared optics serve: hashed caller keys, session ownership and in-process rate limits."""
import logging

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import serve

_GUARD_ENV = (
    http_guard.ENV_API_TOKEN,
    http_guard.ENV_API_KEYS,
    http_guard.ENV_API_KEYS_FILE,
    http_guard.ENV_SHARED,
    http_guard.ENV_RATE_LIMIT,
    http_guard.ENV_RATE_WINDOW,
    http_guard.ENV_AUTH_RATE_LIMIT,
    http_guard.ENV_MAX_SESSIONS,
)
_ROUTES = [
    ("GET", "/variables", {}),
    ("GET", "/events", {}),
    ("GET", "/screenshot", {}),
    ("GET", "/source", {}),
    ("GET", "/elements", {}),
    ("GET", "/screen_elements", {}),
    ("GET", "/driver-id", {}),
    ("GET", "/workspace/stream", {}),
    ("POST", "/action", {"json": {"mode": "keyword", "keyword": "get_text", "params": ["name"]}}),
    ("POST", "/templates", {"json": {"name": "btn", "image_base64": "aaaa"}}),
    ("PUT", "/modules", {"json": {}}),
    ("PUT", "/popup_rules", {"json": {}}),
    ("PUT", "/appium_settings", {"json": {"settings": {}}}),
    ("POST", "/api", {"json": {}}),
    ("DELETE", "/stop", {}),
]
_BAD_CREDENTIALS = [None, "Bearer", "Bearer ", "Basic s3cret-token-value", "Bearer not-the-token"]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in _GUARD_ENV:
        monkeypatch.delenv(name, raising=False)
    http_guard.reset_for_tests()
    yield
    http_guard.reset_for_tests()
    for session_id in list(expose_api.session_manager.sessions):
        expose_api.session_manager.terminate_session(session_id)


@pytest.fixture
def client():
    return TestClient(expose_api.app)


def _install_launch(monkeypatch) -> None:
    real = expose_api.execute_keyword

    async def execute(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(
                execution_id="launch", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "driver"},
            )
        return await real(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", execute)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _use_keys(monkeypatch, **named: str) -> None:
    encoded = ",".join(f"{name}:{http_guard.hash_token(token)}" for name, token in named.items())
    monkeypatch.setenv(http_guard.ENV_API_KEYS, encoded)


def _start(client: TestClient, token: str) -> str:
    response = client.post("/v1/sessions/start", json={}, headers=_bearer(token))
    assert response.status_code == 200
    return response.json()["session_id"]


def test_a_server_without_credentials_still_serves(client):
    assert client.get("/v1/keywords").status_code == 200
    assert client.get("/health").status_code == 200


def test_a_shared_token_still_guards_routes_and_reaches_an_unowned_session(monkeypatch, client):
    token = "s3cret-token-value"
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, http_guard.hash_token(token))
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)

    opened = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(token))
    anonymous = client.get(f"/v1/sessions/{session_id}/variables")

    assert opened.status_code == 200
    assert anonymous.status_code == 401
    assert anonymous.json()["detail"] == "Not authenticated"
    assert token not in anonymous.text


@pytest.mark.parametrize("authorization", _BAD_CREDENTIALS)
def test_rejected_credentials_look_the_same(monkeypatch, client, authorization):
    token = http_guard.new_token()
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:" + http_guard.hash_token(token))
    headers = {"Authorization": authorization} if authorization else {}

    response = client.get("/v1/keywords", headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == "Bearer"
    assert token not in response.text


def test_a_valid_named_key_is_accepted(monkeypatch, client):
    token = http_guard.new_token()
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:" + http_guard.hash_token(token))

    assert client.get("/v1/keywords", headers=_bearer(token)).status_code == 200


def test_a_broken_key_list_does_not_turn_authentication_off(monkeypatch, client):
    token = "s3cret-token-value"
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "not-a-key")

    assert client.get("/v1/keywords", headers=_bearer(token)).status_code == 401


def test_duplicate_key_material_is_rejected(monkeypatch, client):
    token = http_guard.new_token()
    digest = http_guard.hash_token(token)
    monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{digest},bob:{digest}")

    assert client.get("/v1/keywords", headers=_bearer(token)).status_code == 401


def test_a_missing_key_file_fails_closed(monkeypatch, client, tmp_path):
    monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(tmp_path / "absent"))

    assert client.get("/v1/keywords").status_code == 401
    assert client.get("/health").status_code == 200


def test_an_expired_key_matches_a_wrong_key(monkeypatch, client):
    token = http_guard.new_token()
    digest = http_guard.hash_token(token)
    monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{digest}:1")
    expired = client.get("/v1/keywords", headers=_bearer(token))
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "bob:" + http_guard.hash_token(http_guard.new_token()))
    wrong = client.get("/v1/keywords", headers=_bearer(token))

    assert expired.status_code == wrong.status_code == 401
    assert expired.json() == wrong.json()
    assert token not in expired.text


def test_a_key_that_has_not_expired_works(monkeypatch, client):
    token = http_guard.new_token()
    monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{http_guard.hash_token(token)}:9999999999")

    assert client.get("/v1/keywords", headers=_bearer(token)).status_code == 200


def test_tokens_are_not_written_to_logs_or_errors(monkeypatch, client, caplog):
    token = http_guard.new_token()
    wrong = http_guard.new_token()
    digest = http_guard.hash_token(token)
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:" + digest)
    caplog.set_level(logging.DEBUG)

    allowed = client.get("/v1/keywords", headers=_bearer(token))
    rejected = client.get("/v1/keywords", headers=_bearer(wrong))

    assert allowed.status_code == 200
    assert rejected.status_code == 401
    visible = caplog.text + rejected.text
    assert token not in visible
    assert wrong not in visible
    assert digest not in visible


def test_failed_authentication_is_limited_per_address(monkeypatch):
    token = "s3cret-token-value"
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setenv(http_guard.ENV_AUTH_RATE_LIMIT, "2")
    locked = TestClient(expose_api.app, client=("10.1.0.1", 5000))
    other = TestClient(expose_api.app, client=("10.2.0.2", 5000))

    first = locked.get("/v1/keywords")
    second = locked.get("/v1/keywords", headers={"Authorization": "Bearer wrong-token-value"})
    third = locked.get("/v1/keywords", headers=_bearer(token))
    health = locked.get("/health")

    assert [first.status_code, second.status_code, third.status_code, health.status_code] == [401, 401, 429, 200]
    assert int(third.headers["retry-after"]) >= 1
    assert token not in third.text
    assert other.get("/v1/keywords", headers=_bearer(token)).status_code == 200


def test_an_authentication_lock_ends_when_its_window_slides(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(http_guard.time, "monotonic", lambda: now["t"])
    token = "s3cret-token-value"
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setenv(http_guard.ENV_AUTH_RATE_LIMIT, "1")
    monkeypatch.setenv(http_guard.ENV_RATE_WINDOW, "60")
    client = TestClient(expose_api.app, client=("10.4.0.4", 5000))

    assert client.get("/v1/keywords").status_code == 401
    blocked = client.get("/v1/keywords", headers=_bearer(token))
    now["t"] = 1060.0
    allowed = client.get("/v1/keywords", headers=_bearer(token))

    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert allowed.status_code == 200


def test_request_limits_are_per_caller_and_skip_health_checks(monkeypatch, client):
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    monkeypatch.setenv(http_guard.ENV_RATE_LIMIT, "1")

    assert client.get("/v1/keywords", headers=_bearer(alice)).status_code == 200
    blocked = client.get("/v1/keywords", headers=_bearer(alice))
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert client.get("/v1/keywords", headers=_bearer(bob)).status_code == 200
    assert client.get("/health", headers=_bearer(alice)).status_code == 200


def test_a_limit_is_not_applied_to_every_route_when_authentication_is_off(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_RATE_LIMIT, "1")

    assert client.get("/health").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/v1/keywords").status_code == 200
    blocked = client.get("/v1/keywords")
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"].isdigit()


def test_callers_only_see_their_own_sessions(monkeypatch, client):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    alice_id = _start(client, alice)
    bob_id = _start(client, bob)
    expose_api.session_manager.get_session(alice_id).elements.store("note", "alice-only")
    expose_api.session_manager.get_session(bob_id).elements.store("note", "bob-only")

    own = client.get(f"/v1/sessions/{alice_id}/variables", headers=_bearer(alice))
    foreign = client.get(f"/v1/sessions/{bob_id}/variables", headers=_bearer(alice))
    anonymous = client.get(f"/v1/sessions/{bob_id}/variables")
    guessed = client.get("/v1/sessions/00000000-0000-0000-0000-000000000000/variables", headers=_bearer(alice))
    acted = client.post(
        f"/v1/sessions/{bob_id}/action",
        json={"mode": "keyword", "keyword": "get_text", "params": ["name"]},
        headers=_bearer(alice),
    )
    denied_stop = client.delete(f"/v1/sessions/{bob_id}/stop", headers=_bearer(alice))

    assert own.status_code == 200
    assert own.json()["variables"]["note"] == ["alice-only"]
    assert foreign.status_code == acted.status_code == denied_stop.status_code == 404
    assert foreign.json() == acted.json() == guessed.json() == {"detail": expose_api.SESSION_NOT_FOUND}
    assert "bob-only" not in foreign.text
    assert anonymous.status_code == 401
    assert expose_api.session_manager.get_session(bob_id) is not None
    stopped = client.delete(f"/v1/sessions/{alice_id}/stop", headers=_bearer(alice))
    assert stopped.status_code == 200
    assert expose_api.session_manager.get_session(alice_id) is None
    assert expose_api.session_manager.get_session(bob_id) is not None


@pytest.mark.parametrize(("method", "path", "kwargs"), _ROUTES)
def test_no_session_route_is_shared_between_callers(monkeypatch, client, method, path, kwargs):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    owned = _start(client, bob)
    expose_api.session_manager.get_session(owned).elements.store("note", "do-not-leak")

    response = client.request(method, f"/v1/sessions/{owned}{path}", headers=_bearer(alice), **kwargs)

    assert response.status_code == 404
    assert response.json()["detail"] == expose_api.SESSION_NOT_FOUND
    assert "do-not-leak" not in response.text
    assert expose_api.session_manager.get_session(owned) is not None


def test_a_session_with_no_owner_is_not_visible_to_named_callers(monkeypatch, client):
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    expose_api.session_manager.get_session(session_id).elements.store("note", "leftover")
    token = http_guard.new_token()
    _use_keys(monkeypatch, alice=token)

    response = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(token))

    assert response.status_code == 404
    assert "leftover" not in response.text
    assert expose_api.session_manager.get_session(session_id) is None


def test_session_caps_are_per_caller(monkeypatch, client):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    alice_id = _start(client, alice)

    blocked = client.post("/v1/sessions/start", json={}, headers=_bearer(alice))
    bob_id = _start(client, bob)

    assert blocked.status_code == 429
    assert blocked.json()["detail"] == "Session limit reached"
    assert bob_id != alice_id
    assert client.delete(f"/v1/sessions/{alice_id}/stop", headers=_bearer(alice)).status_code == 200
    assert _start(client, alice) != bob_id


def test_shared_mode_defaults_to_eight_sessions_per_caller(monkeypatch, client):
    _install_launch(monkeypatch)
    token = http_guard.new_token()
    _use_keys(monkeypatch, alice=token)
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    for _ in range(8):
        _start(client, token)

    blocked = client.post("/v1/sessions/start", json={}, headers=_bearer(token))

    assert blocked.status_code == 429
    assert len(expose_api.session_manager.sessions) == 8


def test_a_failed_start_releases_the_session_slot(monkeypatch, client):
    token = "s3cret-token-value"
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    fail = {"once": True}

    async def execute(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP and fail["once"]:
            fail["once"] = False
            raise RuntimeError("driver did not open")
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(
                execution_id="launch", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "driver"},
            )
        raise AssertionError(request.keyword)

    monkeypatch.setattr(expose_api, "execute_keyword", execute)
    headers = _bearer(token)

    failed = client.post("/v1/sessions/start", json={}, headers=headers)
    assert failed.status_code == 500
    assert expose_api.session_manager.sessions == {}

    started = client.post("/v1/sessions/start", json={}, headers=headers)
    assert started.status_code == 200
    assert len(expose_api.session_manager.sessions) == 1


def test_removing_a_key_ends_that_callers_sessions(monkeypatch, client, tmp_path):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    path = tmp_path / "keys"
    path.write_text(
        f"alice:{http_guard.hash_token(alice)}\nbob:{http_guard.hash_token(bob)}\n", encoding="utf-8",
    )
    monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(path))
    alice_id = _start(client, alice)
    bob_id = _start(client, bob)
    path.write_text(f"bob:{http_guard.hash_token(bob)}\n", encoding="utf-8")

    rejected = client.get(f"/v1/sessions/{alice_id}/variables", headers=_bearer(alice))
    kept = client.get(f"/v1/sessions/{bob_id}/variables", headers=_bearer(bob))

    assert rejected.status_code == 401
    assert alice not in rejected.text
    assert expose_api.session_manager.get_session(alice_id) is None
    assert kept.status_code == 200
    assert expose_api.session_manager.get_session(bob_id) is not None


def test_rotating_a_key_keeps_the_session_for_the_new_token(monkeypatch, client, tmp_path):
    _install_launch(monkeypatch)
    old, new = http_guard.new_token(), http_guard.new_token()
    path = tmp_path / "keys"
    path.write_text(f"alice:{http_guard.hash_token(old)}\n", encoding="utf-8")
    monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(path))
    session_id = _start(client, old)
    path.write_text(f"alice:{http_guard.hash_token(new)}\n", encoding="utf-8")

    rejected = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(old))
    allowed = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(new))

    assert rejected.status_code == 401
    assert allowed.status_code == 200
    assert expose_api.session_manager.get_session(session_id) is not None


def test_shared_mode_does_not_start_without_a_credential(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *_args, **_kwargs: None)

    def refuse(*_args, **_kwargs):
        raise AssertionError("uvicorn started")

    monkeypatch.setattr(serve.uvicorn, "run", refuse)
    with pytest.raises(OpticsError) as err:
        serve.run_uvicorn_server()
    assert err.value.code == Code.E0501


def test_shared_mode_rejects_requests_until_a_credential_exists(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")

    assert client.get("/v1/keywords").status_code == 401
    assert client.get("/health").status_code == 200


def test_shared_mode_starts_when_a_credential_is_set(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *_args, **_kwargs: None)
    started: dict[str, bool] = {}
    monkeypatch.setattr(serve.uvicorn, "run", lambda *_args, **_kwargs: started.setdefault("ok", True))

    serve.run_uvicorn_server()

    assert started == {"ok": True}


def test_hash_token_rejects_a_short_value():
    with pytest.raises(ValueError, match="16 characters"):
        http_guard.hash_token("too-short")
