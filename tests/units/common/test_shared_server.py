"""Shared optics serve: hashed caller keys, session ownership and in-process rate limits."""
import asyncio
import concurrent.futures
import gc
import hashlib
import logging
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common import session_manager as sessions
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.optics_builder import OpticsBuilder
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
    expose_api._ENV_START_CLEANUP_TIMEOUT,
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


def _reap_finished_workers() -> None:
    finished = {task for task in expose_api._worker_tasks if task.done()}
    expose_api._worker_tasks.difference_update(finished)


async def _worker_left_the_pending_set(task: asyncio.Task) -> None:
    for _ in range(5):
        if task not in expose_api._worker_tasks:
            return
        await asyncio.sleep(0)
    raise AssertionError("construction task was still pending after it finished")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in _GUARD_ENV:
        monkeypatch.delenv(name, raising=False)
    _reap_finished_workers()
    http_guard.reset_for_tests()
    sessions.clear_creation_hooks()
    for name in (
        "_on_start_abandoned", "_on_cleanup_scheduled", "_on_cleanup_done",
        "_on_shutdown_waiting", "_after_published", "_on_published", "_on_operation",
        "_before_workspace_emit", "_on_revoke_closed",
    ):
        monkeypatch.setattr(expose_api, name, None)
    yield
    http_guard.reset_for_tests()
    sessions.clear_creation_hooks()
    for session_id, session in list(expose_api.session_manager.sessions.items()):
        if isinstance(session, sessions.Session):
            expose_api.session_manager.terminate_session(session_id)
        else:
            expose_api.session_manager.sessions.pop(session_id, None)
    expose_api.finish_revocation_cleanup()
    _reap_finished_workers()


@pytest.fixture
def client():
    return TestClient(expose_api.app)


def _install_launch(monkeypatch) -> None:
    async def launch(session_id):
        return expose_api.ExecutionResponse(
            execution_id="launch", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "driver"},
        )

    monkeypatch.setattr(expose_api, "_launch_new_session", launch)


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


def test_tokens_are_not_written_to_logs_or_errors(monkeypatch, client, internal_log, caplog):
    token = http_guard.new_token()
    wrong = http_guard.new_token()
    digest = http_guard.hash_token(token)
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:" + digest)
    caplog.set_level(logging.DEBUG)

    allowed = client.get("/v1/keywords", headers=_bearer(token))
    rejected = client.get("/v1/keywords", headers=_bearer(wrong))

    assert allowed.status_code == 200
    assert rejected.status_code == 401
    visible = " ".join(message for _level, message in internal_log) + caplog.text + rejected.text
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

    async def launch(session_id):
        if fail["once"]:
            fail["once"] = False
            raise RuntimeError("driver did not open")
        return expose_api.ExecutionResponse(
            execution_id="launch", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "driver"},
        )

    monkeypatch.setattr(expose_api, "_launch_new_session", launch)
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


def _stub_serve_start(monkeypatch) -> dict[str, bool]:
    started: dict[str, bool] = {}
    monkeypatch.setattr(serve, "_apply_optics_logging_to_uvicorn", lambda: None)
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(serve.uvicorn, "run", lambda *_args, **_kwargs: started.setdefault("ok", True))
    return started


def test_shared_mode_does_not_start_without_a_credential(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    _stub_serve_start(monkeypatch)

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
    started = _stub_serve_start(monkeypatch)

    serve.run_uvicorn_server()

    assert started == {"ok": True}


def test_shared_mode_stays_off_without_the_switch(monkeypatch):
    started = _stub_serve_start(monkeypatch)

    serve.run_uvicorn_server()

    assert started == {"ok": True}


@pytest.mark.parametrize("setup", ["missing-file", "invalid", "expired"])
def test_shared_mode_refuses_a_credential_that_cannot_authenticate(monkeypatch, tmp_path, setup):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    if setup == "missing-file":
        monkeypatch.setenv(http_guard.ENV_API_KEYS_FILE, str(tmp_path / "missing"))
    elif setup == "invalid":
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "not-a-key")
    else:
        token = http_guard.new_token()
        monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{http_guard.hash_token(token)}:1")
    _stub_serve_start(monkeypatch)

    def refuse(*_args, **_kwargs):
        raise AssertionError("uvicorn started")

    monkeypatch.setattr(serve.uvicorn, "run", refuse)

    with pytest.raises(OpticsError) as err:
        serve.run_uvicorn_server()

    assert err.value.code == Code.E0501


def test_shared_mode_starts_with_one_named_key(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    _use_keys(monkeypatch, alice=http_guard.new_token())
    started = _stub_serve_start(monkeypatch)

    serve.run_uvicorn_server()

    assert started == {"ok": True}


def test_a_named_key_can_rotate_after_shared_mode_has_started(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    old, new = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=old)
    http_guard.ensure_shared_configured()
    _install_launch(monkeypatch)
    session_id = _start(client, old)
    _use_keys(monkeypatch, alice=new)

    rejected = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(old))
    allowed = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(new))

    assert rejected.status_code == 401
    assert allowed.status_code == 200
    assert expose_api.session_manager.get_session(session_id) is not None


def test_hash_token_rejects_a_short_value():
    with pytest.raises(ValueError, match="16 characters"):
        http_guard.hash_token("too-short")


def _revoke_alice(monkeypatch) -> None:
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "bob:" + http_guard.hash_token(http_guard.new_token()))


def test_a_key_removed_before_publication_is_not_a_session(monkeypatch, client):
    _install_launch(monkeypatch)
    alice = http_guard.new_token()
    _use_keys(monkeypatch, alice=alice)
    http_guard.set_publication_hooks(before=lambda: _revoke_alice(monkeypatch))

    response = client.post("/v1/sessions/start", json={}, headers=_bearer(alice))

    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated"
    assert alice not in response.text
    assert expose_api.session_manager.sessions == {}


def test_a_key_removed_as_the_session_is_inserted_is_not_returned(monkeypatch, client):
    _install_launch(monkeypatch)
    alice = http_guard.new_token()
    _use_keys(monkeypatch, alice=alice)
    http_guard.set_publication_hooks(after=lambda: _revoke_alice(monkeypatch))

    response = client.post("/v1/sessions/start", json={}, headers=_bearer(alice))

    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated"
    assert expose_api.session_manager.sessions == {}


def test_a_publication_that_observes_a_removed_key_ends_that_callers_sessions(monkeypatch, client):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    alice_id = _start(client, alice)

    def remove_alice() -> None:
        _use_keys(monkeypatch, bob=bob)

    http_guard.set_publication_hooks(before=remove_alice)
    response = client.post("/v1/sessions/start", json={}, headers=_bearer(bob))

    assert response.status_code == 200
    assert expose_api.session_manager.get_session(alice_id) is None
    assert expose_api.session_manager.get_session(response.json()["session_id"]).caller_id == "bob"
    assert "alice" not in http_guard._previous


def test_a_stale_refresh_cannot_restore_a_removed_caller(monkeypatch, client):
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    alice_id = _start(client, alice)
    entered, release = threading.Event(), threading.Event()
    real_read = http_guard._read_material
    first = True

    def delayed():
        nonlocal first
        material, generation = real_read()
        if first:
            first = False
            entered.set()
            assert release.wait(5)
        return material, generation

    monkeypatch.setattr(http_guard, "_read_material", delayed)
    refresher = threading.Thread(target=http_guard._refresh)
    refresher.start()
    try:
        assert entered.wait(5)
        _use_keys(monkeypatch, bob=bob)
        http_guard._refresh()
    finally:
        release.set()
    refresher.join(5)

    assert not refresher.is_alive()
    assert expose_api.session_manager.get_session(alice_id) is None
    assert "alice" not in http_guard._previous
    http_guard._refresh()
    assert "alice" not in http_guard._previous


def test_an_unchanged_key_is_kept_until_it_expires(monkeypatch, client):
    _install_launch(monkeypatch)
    now = {"t": 1_000.0}
    monkeypatch.setattr(http_guard.time, "time", lambda: now["t"])
    alice = http_guard.new_token()
    monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{http_guard.hash_token(alice)}:1500")
    session_id = _start(client, alice)

    http_guard._refresh()
    assert expose_api.session_manager.get_session(session_id) is not None
    assert "alice" in http_guard._previous

    now["t"] = 1_500.0
    http_guard._refresh()
    assert expose_api.session_manager.get_session(session_id) is None
    assert "alice" not in http_guard._previous


def test_a_stale_generation_cannot_restore_a_revoked_caller(monkeypatch):
    now = {"t": 1_000.0}
    monkeypatch.setattr(http_guard.time, "time", lambda: now["t"])
    monkeypatch.setenv(http_guard.ENV_API_KEYS, f"alice:{http_guard.hash_token(http_guard.new_token())}:1500")
    http_guard._refresh()
    material, generation = http_guard._read_material()
    assert "alice" in http_guard._previous

    now["t"] = 1_500.0
    http_guard._refresh()
    assert "alice" not in http_guard._previous
    _use_keys(monkeypatch, bob=http_guard.new_token())
    http_guard._refresh()

    with http_guard._publish_lock:
        gone, _drop, current = http_guard._adopt(material, generation)

    assert gone == set()
    assert "alice" not in http_guard._names(current)
    assert "alice" not in http_guard._previous


class _Streamed:
    def __init__(self) -> None:
        self.session_id = "stream-1"
        self.event_queue: asyncio.Queue = asyncio.Queue()
        self._revoked = False

    def was_revoked(self) -> bool:
        return self._revoked

    def mark_revoked(self) -> None:
        self._revoked = True


async def test_revocation_ends_an_event_stream_and_rotation_does_not(monkeypatch):
    session = _Streamed()
    monkeypatch.setitem(expose_api.session_manager.sessions, session.session_id, session)
    gen = expose_api.event_generator(session)
    await session.event_queue.put({"kept": True})
    first = await gen.__anext__()
    await session.event_queue.put({"still": True})
    second = await gen.__anext__()
    session.mark_revoked()
    expose_api.session_manager.sessions.pop(session.session_id)
    expose_api._wake_event_stream(session)
    await session.event_queue.put({"secret": True})
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()
    await gen.aclose()

    assert "kept" in first[expose_api.KEY_DATA]
    assert "still" in second[expose_api.KEY_DATA]
    assert "secret" not in first[expose_api.KEY_DATA] + second[expose_api.KEY_DATA]


async def test_revocation_during_launch_does_not_return_the_session(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def launch(_session_id):
        entered.set()
        await release.wait()
        return expose_api.ExecutionResponse(
            execution_id="launch", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "driver"},
        )

    monkeypatch.setattr(expose_api, "_launch_new_session", launch)
    alice = http_guard.new_token()
    _use_keys(monkeypatch, alice=alice)
    marker = http_guard._caller.set("alice")
    task = asyncio.create_task(expose_api.create_session(expose_api.SessionConfig()))
    http_guard._caller.reset(marker)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        _use_keys(monkeypatch, bob=http_guard.new_token())
        http_guard._refresh()
        release.set()
        with pytest.raises(HTTPException) as denied:
            await task
    finally:
        release.set()

    assert denied.value.status_code == 401
    assert expose_api.session_manager.sessions == {}


def test_a_non_finite_cleanup_timeout_uses_the_default(monkeypatch):
    monkeypatch.setenv(expose_api._ENV_START_CLEANUP_TIMEOUT, "inf")
    assert expose_api._cleanup_timeout_s() == expose_api._START_CLEANUP_TIMEOUT_S
    monkeypatch.setenv(expose_api._ENV_START_CLEANUP_TIMEOUT, "nan")
    assert expose_api._cleanup_timeout_s() == expose_api._START_CLEANUP_TIMEOUT_S
    monkeypatch.setenv(expose_api._ENV_START_CLEANUP_TIMEOUT, "0")
    assert expose_api._cleanup_timeout_s() == 0


def test_a_finished_revocation_thread_is_forgotten(monkeypatch):
    done = threading.Event()
    monkeypatch.setattr(expose_api, "_on_revoke_closed", done.set)
    expose_api._close_revoked_later([])
    assert done.wait(5)
    expose_api.finish_revocation_cleanup()
    assert expose_api._revoke_threads == set()


async def test_mcp_observer_and_shutdown_use_the_in_process_path(monkeypatch):
    from optics_framework.helper import mcp_server

    monkeypatch.setattr(mcp_server, "_owned", lambda _sid: object())
    seen: list[str] = []

    async def execute(_sid, request):
        seen.append(request.keyword)
        if request.keyword == expose_api.KEYWORD_CLOSE_AND_TERMINATE_APP:
            raise HTTPException(status_code=404, detail="Session not found")
        return expose_api.ExecutionResponse(
            execution_id="observe", status=expose_api.STATUS_SUCCESS, data={expose_api.KEY_RESULT: "png"},
        )

    terminated: list[str] = []
    monkeypatch.setattr(expose_api, "execute_in_process", execute)
    monkeypatch.setattr(expose_api.session_manager, "terminate_session", lambda sid: terminated.append(sid))

    assert await mcp_server._observe("sid", "capture_screenshot") == "png"
    await mcp_server._end("sid")

    assert seen == ["capture_screenshot", expose_api.KEYWORD_CLOSE_AND_TERMINATE_APP]
    assert terminated == ["sid"]


def test_a_same_name_rotation_during_publication_keeps_the_session(monkeypatch, client):
    _install_launch(monkeypatch)
    old, new = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=old)
    http_guard.set_publication_hooks(after=lambda: _use_keys(monkeypatch, alice=new))
    session_id = _start(client, old)

    rejected = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(old))
    allowed = client.get(f"/v1/sessions/{session_id}/variables", headers=_bearer(new))

    assert rejected.status_code == 401
    assert allowed.status_code == 200
    assert expose_api.session_manager.get_session(session_id).caller_id == "alice"


def test_unowned_sessions_remain_for_local_and_single_token_use(monkeypatch):
    local_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    http_guard._refresh()
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    token_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    http_guard._refresh()

    assert expose_api.session_manager.get_session(local_id) is not None
    assert expose_api.session_manager.get_session(token_id) is not None
    assert expose_api.session_manager.get_session(token_id).caller_id is None


@pytest.mark.parametrize("kind", ["token", "keys", "shared"])
async def test_in_process_start_and_execution_ignore_http_credentials(monkeypatch, kind):
    token = http_guard.new_token()
    if kind == "keys":
        _use_keys(monkeypatch, alice=token)
    else:
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
        if kind == "shared":
            monkeypatch.setenv(http_guard.ENV_SHARED, "1")
    _install_launch(monkeypatch)
    real_build = expose_api.build_keywords

    class _PopupRun:
        def _start_popup_run(self) -> None:
            return None

    def _without_device(session, device=True):
        built = real_build(session, device=False)
        built.action_keyword = _PopupRun()
        return built

    monkeypatch.setattr(expose_api, "build_keywords", _without_device)

    started = await expose_api.create_session(expose_api.SessionConfig())
    session_id = started.session_id
    request = expose_api.ExecuteRequest(mode="keyword", keyword="Evaluate", params=["1+1"])
    ran = await expose_api.execute_in_process(session_id, request)
    with pytest.raises(HTTPException) as denied:
        await expose_api.execute_keyword(session_id, request)
    expose_api.session_manager.terminate_session(session_id)

    assert expose_api.session_manager.get_session(session_id) is None
    assert ran.status == expose_api.STATUS_SUCCESS
    assert ran.data[expose_api.KEY_RESULT] == 2
    assert denied.value.status_code == 404
    assert "2" not in str(denied.value.detail)


def _cap_one(monkeypatch) -> None:
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    _install_launch(monkeypatch)


async def _start_as_shared(config: expose_api.SessionConfig | None = None):
    marker = http_guard._caller.set(http_guard.SHARED_ID)
    try:
        return await expose_api.create_session(expose_api.SessionConfig() if config is None else config)
    finally:
        http_guard._caller.reset(marker)


async def test_cancelling_during_session_init_keeps_the_slot_until_cleanup(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(during_init=during_init)
    abandoned, done = threading.Event(), threading.Event()
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    assert await asyncio.to_thread(entered.wait, 5)
    first.cancel()
    assert await asyncio.to_thread(abandoned.wait, 5)
    assert expose_api.session_manager.sessions == {}
    with pytest.raises(HTTPException) as blocked:
        await _start_as_shared()
    assert blocked.value.status_code == 429
    release.set()
    assert await asyncio.to_thread(done.wait, 5)
    with pytest.raises(asyncio.CancelledError):
        await first
    assert expose_api.session_manager.sessions == {}
    retry = await _start_as_shared()
    assert retry.session_id
    assert len(expose_api.session_manager.sessions) == 1


async def test_the_construction_task_is_kept_until_the_worker_finishes(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()
    operations: list[expose_api.StartOperation] = []

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    monkeypatch.setattr(expose_api, "_on_operation", operations.append)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        worker = operations[0]._worker
        assert worker is not None
        assert worker in expose_api._worker_tasks
        assert not worker.done()
        assert worker.cancelling() == 0
        gc.collect()
        assert worker in expose_api._worker_tasks
        assert not worker.done()
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        assert worker in expose_api._worker_tasks
        assert not worker.done()
        assert worker.cancelling() == 0
        with pytest.raises(HTTPException) as blocked:
            await _start_as_shared()
        assert blocked.value.status_code == 429
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait([worker])
    await _worker_left_the_pending_set(worker)

    assert worker.done()
    assert not worker.cancelled()
    assert worker.exception() is None
    assert operations[0]._worker is worker
    assert expose_api.session_manager.sessions == {}
    assert http_guard.SHARED_ID not in http_guard._pending
    sessions.clear_creation_hooks()
    published = await _start_as_shared()
    published_worker = operations[1]._worker
    assert published_worker is not None
    await asyncio.wait([published_worker])
    await _worker_left_the_pending_set(published_worker)

    assert published.session_id in expose_api.session_manager.sessions
    assert published_worker.done()
    assert not published_worker.cancelled()
    assert published_worker.exception() is None
    assert http_guard.SHARED_ID not in http_guard._pending
    with pytest.raises(HTTPException) as full:
        await _start_as_shared()
    assert full.value.status_code == 429


async def test_an_escaped_construction_failure_is_retrieved(monkeypatch, internal_log):
    _cap_one(monkeypatch)
    operations: list[expose_api.StartOperation] = []

    def escape(self, *_args):
        self._deliver(None, RuntimeError("worker escaped"))
        raise RuntimeError("worker escaped")

    monkeypatch.setattr(expose_api.StartOperation, "_construct", escape)
    monkeypatch.setattr(expose_api, "_on_operation", operations.append)
    with pytest.raises(HTTPException) as failed:
        await _start_as_shared()
    worker = operations[0]._worker
    assert worker is not None
    await asyncio.wait([worker])
    await _worker_left_the_pending_set(worker)

    assert failed.value.status_code == 500
    assert worker.done()
    assert not worker.cancelled()
    assert isinstance(worker.exception(), RuntimeError)
    assert operations[0]._worker is worker
    assert any(message == "Session start task failed: worker escaped" for _level, message in internal_log)
    assert expose_api.session_manager.sessions == {}
    assert http_guard.SHARED_ID not in http_guard._pending


async def test_cancelling_before_publication_never_returns_the_session(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def before_insert() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(before_insert=before_insert)
    abandoned, done = threading.Event(), threading.Event()
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    assert await asyncio.to_thread(entered.wait, 5)
    assert expose_api.session_manager.sessions == {}
    first.cancel()
    assert await asyncio.to_thread(abandoned.wait, 5)
    with pytest.raises(HTTPException) as blocked:
        await _start_as_shared()
    assert blocked.value.status_code == 429
    release.set()
    assert await asyncio.to_thread(done.wait, 5)
    with pytest.raises(asyncio.CancelledError):
        await first
    assert expose_api.session_manager.sessions == {}
    retry = await _start_as_shared()
    assert len(expose_api.session_manager.sessions) == 1
    assert retry.session_id


async def test_cancelling_after_publication_removes_the_session(monkeypatch):
    _cap_one(monkeypatch)
    entered = threading.Event()
    stop = asyncio.Event()

    async def after_publish() -> None:
        entered.set()
        await stop.wait()

    monkeypatch.setattr(expose_api, "_after_published", after_publish)
    done = threading.Event()
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert len(expose_api.session_manager.sessions) == 1
        first.cancel()
        assert await asyncio.to_thread(done.wait, 5)
        with pytest.raises(asyncio.CancelledError):
            await first
        assert expose_api.session_manager.sessions == {}
        monkeypatch.setattr(expose_api, "_after_published", None)
        retry = await _start_as_shared()
        assert len(expose_api.session_manager.sessions) == 1
        assert retry.session_id
    finally:
        stop.set()


class _RecordingDriver:
    def __init__(self) -> None:
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True


def _record_drivers(monkeypatch) -> list[_RecordingDriver]:
    created: list[_RecordingDriver] = []

    def get_driver(_self):
        driver = _RecordingDriver()
        created.append(driver)
        return InstanceFallback([driver])

    monkeypatch.setattr(OpticsBuilder, "get_driver", get_driver)
    return created


def _cap(monkeypatch, limit: str) -> None:
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, limit)


async def _leave_lifespan() -> None:
    lifespan = expose_api._end_sessions_on_shutdown(expose_api.app)
    await lifespan.__aenter__()
    await lifespan.__aexit__(None, None, None)


async def test_shutdown_closes_a_session_whose_start_was_cancelled(monkeypatch):
    _cap(monkeypatch, "1")
    drivers = _record_drivers(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    scheduled, waiting = threading.Event(), threading.Event()

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_cleanup_scheduled", scheduled.set)
    monkeypatch.setattr(expose_api, "_on_shutdown_waiting", waiting.set)
    first = asyncio.create_task(_start_as_shared(expose_api.SessionConfig(driver_sources=["appium"])))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(scheduled.wait, 5)
        assert expose_api._cleanup_tasks
        shutdown = asyncio.create_task(_leave_lifespan())
        assert await asyncio.to_thread(waiting.wait, 5)
        assert not shutdown.done()
        assert expose_api.session_manager.sessions == {}
        assert http_guard._pending.get(http_guard.SHARED_ID) == 1
        release.set()
        await shutdown
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert expose_api.session_manager.sessions == {}
    assert [driver.terminated for driver in drivers] == [True]
    assert http_guard.SHARED_ID not in http_guard._pending


async def test_shutdown_waits_for_every_cancelled_start(monkeypatch):
    _cap(monkeypatch, "2")
    drivers = _record_drivers(monkeypatch)
    release, both, scheduled_both = threading.Event(), threading.Event(), threading.Event()
    waiting = threading.Event()
    arrived = 0
    scheduled = 0
    gate = threading.Lock()

    def during_init() -> None:
        nonlocal arrived
        with gate:
            arrived += 1
            if arrived == 2:
                both.set()
        assert release.wait(5)

    def note_scheduled() -> None:
        nonlocal scheduled
        scheduled += 1
        if scheduled == 2:
            scheduled_both.set()

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_cleanup_scheduled", note_scheduled)
    monkeypatch.setattr(expose_api, "_on_shutdown_waiting", waiting.set)
    config = expose_api.SessionConfig(driver_sources=["appium"])
    first = asyncio.create_task(_start_as_shared(config))
    second = asyncio.create_task(_start_as_shared(config))
    try:
        assert await asyncio.to_thread(both.wait, 5)
        first.cancel()
        second.cancel()
        assert await asyncio.to_thread(scheduled_both.wait, 5)
        assert len(expose_api._cleanup_tasks) == 2
        shutdown = asyncio.create_task(_leave_lifespan())
        assert await asyncio.to_thread(waiting.wait, 5)
        assert not shutdown.done()
        release.set()
        await shutdown
    finally:
        release.set()
    for task in (first, second):
        with pytest.raises(asyncio.CancelledError):
            await task

    assert expose_api.session_manager.sessions == {}
    assert [driver.terminated for driver in drivers] == [True, True]
    assert http_guard.SHARED_ID not in http_guard._pending


async def test_a_cleanup_that_fails_still_releases_its_reservation(monkeypatch, internal_log):
    _cap(monkeypatch, "1")
    drivers = _record_drivers(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    scheduled, waiting = threading.Event(), threading.Event()
    manager = expose_api.session_manager
    real = manager.discard_unpublished
    failed = False

    def discard(session) -> None:
        nonlocal failed
        real(session)
        failed = True
        raise RuntimeError("close failed")

    monkeypatch.setattr(manager, "discard_unpublished", discard)

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_cleanup_scheduled", scheduled.set)
    monkeypatch.setattr(expose_api, "_on_shutdown_waiting", waiting.set)
    first = asyncio.create_task(_start_as_shared(expose_api.SessionConfig(driver_sources=["appium"])))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(scheduled.wait, 5)
        shutdown = asyncio.create_task(_leave_lifespan())
        assert await asyncio.to_thread(waiting.wait, 5)
        release.set()
        await shutdown
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert failed
    assert expose_api.session_manager.sessions == {}
    assert [driver.terminated for driver in drivers] == [True]
    assert http_guard.SHARED_ID not in http_guard._pending
    assert any("close failed" in message for _level, message in internal_log)


async def test_a_cleanup_timeout_leaves_the_worker_running_and_keeps_the_reservation(monkeypatch):
    _cap(monkeypatch, "1")
    drivers = _record_drivers(monkeypatch)
    entered, release, done, scheduled = threading.Event(), threading.Event(), threading.Event(), threading.Event()

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_scheduled", scheduled.set)
    first = asyncio.create_task(_start_as_shared(expose_api.SessionConfig(driver_sources=["appium"])))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(scheduled.wait, 5)
        monkeypatch.setattr(expose_api, "_cleanup_timeout_s", lambda: 0)
        await expose_api._finish_start_cleanups()
        task = next(iter(expose_api._cleanup_tasks))
        assert not task.done()
        assert task.cancelling() == 0
        assert http_guard._pending.get(http_guard.SHARED_ID) == 1
        assert expose_api.session_manager.sessions == {}
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
        await asyncio.wait([task])
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert task.done()
    assert not task.cancelled()
    assert expose_api.session_manager.sessions == {}
    assert [driver.terminated for driver in drivers] == [True]
    assert http_guard.SHARED_ID not in http_guard._pending


async def test_shutdown_does_not_wait_when_nothing_is_being_built(monkeypatch):
    def refuse() -> None:
        raise AssertionError("shutdown waited with no session being built")

    monkeypatch.setattr(expose_api, "_on_shutdown_waiting", refuse)
    lifespan = expose_api._end_sessions_on_shutdown(expose_api.app)
    await lifespan.__aenter__()
    await lifespan.__aexit__(None, None, None)
    assert expose_api._cleanup_tasks == set()


async def test_cancelling_just_after_publication_closes_before_the_request_claims(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()

    def published() -> None:
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(expose_api, "_on_published", published)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert len(expose_api.session_manager.sessions) == 1
        assert http_guard.SHARED_ID not in http_guard._pending
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        assert len(expose_api.session_manager.sessions) == 1
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert expose_api.session_manager.sessions == {}
    assert http_guard.SHARED_ID not in http_guard._pending
    retry = await _start_as_shared()
    assert len(expose_api.session_manager.sessions) == 1
    assert retry.session_id


async def test_a_published_session_is_counted_once(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "2")
    _install_launch(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    held = True

    def published() -> None:
        nonlocal held
        if not held:
            return
        held = False
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(expose_api, "_on_published", published)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert len(expose_api.session_manager.sessions) == 1
        assert http_guard.SHARED_ID not in http_guard._pending
        second = await _start_as_shared()
    finally:
        release.set()
    opened = await first

    assert opened.session_id != second.session_id
    assert len(expose_api.session_manager.sessions) == 2


async def test_driver_teardown_keeps_the_slot_and_stops_once(monkeypatch):
    _cap_one(monkeypatch)
    hook_entered, hook_release = threading.Event(), threading.Event()
    term_entered, term_release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()
    calls = 0

    class _Blocking:
        def terminate(self) -> None:
            nonlocal calls
            calls += 1
            term_entered.set()
            assert term_release.wait(5)

    def get_driver(_self):
        return InstanceFallback([_Blocking()])

    def published() -> None:
        hook_entered.set()
        assert hook_release.wait(5)

    monkeypatch.setattr(OpticsBuilder, "get_driver", get_driver)
    monkeypatch.setattr(expose_api, "_on_published", published)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared(expose_api.SessionConfig(driver_sources=["appium"])))
    try:
        assert await asyncio.to_thread(hook_entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        monkeypatch.delenv(http_guard.ENV_API_TOKEN)
        http_guard._refresh()
        assert await asyncio.to_thread(term_entered.wait, 5)
        assert http_guard._closing.get(http_guard.SHARED_ID) == 1
        with pytest.raises(HTTPException) as blocked:
            await _start_as_shared()
        assert blocked.value.status_code == 429
        assert calls == 1
        hook_release.set()
        term_release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        hook_release.set()
        term_release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    expose_api.finish_revocation_cleanup()

    assert calls == 1
    assert expose_api.session_manager.sessions == {}
    assert http_guard.SHARED_ID not in http_guard._pending
    assert http_guard.SHARED_ID not in http_guard._closing
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    retry = await _start_as_shared()
    assert retry.session_id


def _two_drivers():
    class _Driver:
        def __init__(self) -> None:
            self.stops = 0

        def terminate(self) -> None:
            self.stops += 1

    return _Driver(), _Driver()


async def test_revocation_during_routing_stops_every_driver_once(monkeypatch):
    one, two = _two_drivers()
    during = []
    real_one, real_two = one.terminate, two.terminate

    def record(stop) -> None:
        def terminate() -> None:
            during.append(len(session.driver.instances))
            stop()

        return terminate

    one.terminate = record(real_one)
    two.terminate = record(real_two)
    done = threading.Event()
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    session = expose_api.session_manager.get_session(session_id)
    session.caller_id = "alice"
    session.driver = InstanceFallback([one, two])
    session._configured_drivers = [one, two]
    session.note_stream_loop(asyncio.get_running_loop())
    monkeypatch.setattr(expose_api, "_on_revoke_closed", done.set)
    gen = expose_api.event_generator(session)
    waiting = asyncio.create_task(gen.__anext__())
    await asyncio.sleep(0)

    def revoke() -> None:
        with session.driver.routed_to(one):
            expose_api._end_revoked({"alice"}, False)
            assert done.wait(5)

    worker = threading.Thread(target=revoke)
    worker.start()
    with pytest.raises(StopAsyncIteration):
        await waiting
    worker.join(5)

    assert not worker.is_alive()
    assert during == [1, 1]
    assert (one.stops, two.stops) == (1, 1)
    assert session_id not in expose_api.session_manager.sessions
    expose_api._end_revoked({"alice"}, False)
    expose_api.session_manager.terminate_session(session_id)
    assert (one.stops, two.stops) == (1, 1)
    await gen.aclose()


def test_a_closed_stream_loop_still_stops_every_driver(monkeypatch):
    one, two = _two_drivers()
    done = threading.Event()
    loop = asyncio.new_event_loop()
    loop.close()
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    session = expose_api.session_manager.get_session(session_id)
    session.caller_id = "alice"
    session.driver = InstanceFallback([one, two])
    session._configured_drivers = [one, two]
    session.note_stream_loop(loop)
    monkeypatch.setattr(expose_api, "_on_revoke_closed", done.set)

    expose_api._end_revoked({"alice"}, False)

    assert done.wait(5)
    assert (one.stops, two.stops) == (1, 1)
    assert session_id not in expose_api.session_manager.sessions
    expose_api.session_manager.terminate_session(session_id)
    assert (one.stops, two.stops) == (1, 1)


async def test_a_rejected_worker_submission_releases_its_reservation(monkeypatch):
    _cap_one(monkeypatch)
    releases = 0
    real_release = http_guard.release_reservation
    real_submit = asyncio.to_thread

    def count(caller) -> None:
        nonlocal releases
        releases += 1
        real_release(caller)

    def fail_submit(*_args, **_kwargs):
        raise RuntimeError("cannot start new thread")

    monkeypatch.setattr(http_guard, "release_reservation", count)
    monkeypatch.setattr(asyncio, "to_thread", fail_submit)
    started = _start_as_shared()
    with pytest.raises(HTTPException) as failed:
        await asyncio.wait_for(started, 5)

    assert failed.value.status_code == 500
    assert releases == 1
    assert http_guard.SHARED_ID not in http_guard._pending
    assert expose_api.session_manager.sessions == {}
    monkeypatch.setattr(asyncio, "to_thread", real_submit)
    opened = await _start_as_shared()
    assert opened.session_id


async def test_a_worker_that_cannot_start_releases_its_reservation(monkeypatch):
    _cap_one(monkeypatch)
    late: list[tuple] = []
    releases = 0
    real_release = http_guard.release_reservation
    real_submit = asyncio.to_thread

    def count(caller) -> None:
        nonlocal releases
        releases += 1
        real_release(caller)

    async def fail_submit(func, /, *args, **kwargs):
        late.append((func, args, kwargs))
        raise RuntimeError("cannot start new thread")

    monkeypatch.setattr(http_guard, "release_reservation", count)
    monkeypatch.setattr(asyncio, "to_thread", fail_submit)
    started = _start_as_shared()
    with pytest.raises(HTTPException) as failed:
        await asyncio.wait_for(started, 5)
    func, args, kwargs = late[0]
    func(*args, **kwargs)

    assert failed.value.status_code == 500
    assert releases == 1
    assert http_guard.SHARED_ID not in http_guard._pending
    assert expose_api.session_manager.sessions == {}
    monkeypatch.setattr(asyncio, "to_thread", real_submit)
    opened = await _start_as_shared()
    assert opened.session_id
    assert len(expose_api.session_manager.sessions) == 1


def _watchers() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "optics-start-watch"]


async def _spin_until(ready) -> None:
    for _ in range(10_000):
        if ready():
            return
        await asyncio.sleep(0)
    pytest.fail("the queued start did not reach the expected state")


async def test_cancelling_while_the_worker_is_queued_still_releases_the_reservation(monkeypatch):
    _cap_one(monkeypatch)
    releases = 0
    real_release = http_guard.release_reservation
    operations: list[expose_api.StartOperation] = []

    def count(caller) -> None:
        nonlocal releases
        releases += 1
        real_release(caller)

    monkeypatch.setattr(http_guard, "release_reservation", count)
    monkeypatch.setattr(expose_api, "_on_operation", operations.append)
    loop = asyncio.get_running_loop()
    previous = loop._default_executor
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="optics-queued-start")
    loop._default_executor = pool
    held = threading.Event()
    inside = threading.Event()

    def block() -> None:
        inside.set()
        held.wait(5)

    blocker = loop.run_in_executor(None, block)
    try:
        assert inside.wait(5)
        first = asyncio.create_task(_start_as_shared())
        await _spin_until(lambda: pool._work_queue.qsize() >= 1 and bool(operations))
        operation = operations[0]
        assert http_guard._pending.get(http_guard.SHARED_ID) == 1
        assert operation._phase == expose_api._Phase.CONSTRUCTING
        assert not operation.finished.is_set()

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await _spin_until(lambda: any(thread.is_alive() for thread in _watchers()))

        assert operation._phase == expose_api._Phase.ABANDONED
        assert not operation.finished.is_set()
        assert releases == 0
        assert http_guard._pending.get(http_guard.SHARED_ID) == 1
        assert expose_api.session_manager.sessions == {}
        held.set()
        assert operation.finished.wait(5)
        for thread in _watchers():
            thread.join(5)
            assert not thread.is_alive()

        assert releases == 1
        assert operation._phase == expose_api._Phase.CLEANED
        assert http_guard.SHARED_ID not in http_guard._pending
        assert expose_api.session_manager.sessions == {}
        assert pool._work_queue.qsize() == 0
        opened = await _start_as_shared()
        assert opened.session_id
        assert len(expose_api.session_manager.sessions) == 1
        assert releases == 1
    finally:
        held.set()
        loop._default_executor = previous
        pool.shutdown(wait=True, cancel_futures=True)
        if blocker.done() and not blocker.cancelled():
            blocker.exception()


async def test_same_name_rotation_does_not_close_the_event_stream(monkeypatch):
    _cap_one(monkeypatch)
    opened = await _start_as_shared()
    session = expose_api.session_manager.get_session(opened.session_id)
    gen = expose_api.event_generator(session)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "rotated-token-value")
    http_guard._refresh()
    await session.event_queue.put({"still": True})
    delivered = await gen.__anext__()
    await gen.aclose()

    assert "still" in delivered[expose_api.KEY_DATA]
    assert expose_api.session_manager.get_session(opened.session_id) is session
    assert not session.was_revoked()


async def test_a_repeated_cancel_releases_the_reservation_once(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()
    operations: list = []
    releases = 0
    real_release = http_guard.release_reservation

    def during_init() -> None:
        entered.set()
        assert release.wait(5)

    def count(caller) -> None:
        nonlocal releases
        releases += 1
        real_release(caller)

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(http_guard, "release_reservation", count)
    monkeypatch.setattr(expose_api, "_on_operation", operations.append)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        assert operations[0].mark_abandoned() == "none"
        assert operations[0].mark_abandoned() == "none"
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert releases == 1
    assert http_guard.SHARED_ID not in http_guard._pending
    assert expose_api.session_manager.sessions == {}


async def test_a_cancelled_start_that_fails_to_build_releases_its_reservation(monkeypatch):
    _cap_one(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()

    def during_init() -> None:
        entered.set()
        assert release.wait(5)
        raise RuntimeError("build failed")

    sessions.set_creation_hooks(during_init=during_init)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    first = asyncio.create_task(_start_as_shared())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        with pytest.raises(HTTPException) as blocked:
            await _start_as_shared()
        assert blocked.value.status_code == 429
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert expose_api.session_manager.sessions == {}
    assert http_guard.SHARED_ID not in http_guard._pending
    sessions.clear_creation_hooks()
    retry = await _start_as_shared()
    assert len(expose_api.session_manager.sessions) == 1
    assert retry.session_id


async def test_revoking_a_key_while_the_start_is_abandoned_leaves_no_session(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    drivers = _record_drivers(monkeypatch)
    alice = http_guard.new_token()
    _use_keys(monkeypatch, alice=alice)
    entered, release = threading.Event(), threading.Event()
    abandoned, done = threading.Event(), threading.Event()
    releases = 0
    real_release = http_guard.release_reservation

    def before() -> None:
        entered.set()
        assert release.wait(5)

    def count(caller) -> None:
        nonlocal releases
        releases += 1
        real_release(caller)

    http_guard.set_publication_hooks(before=before)
    monkeypatch.setattr(http_guard, "release_reservation", count)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)

    async def start():
        marker = http_guard._caller.set("alice")
        try:
            return await expose_api.create_session(
                expose_api.SessionConfig(driver_sources=["appium"]),
            )
        finally:
            http_guard._caller.reset(marker)

    first = asyncio.create_task(start())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        _revoke_alice(monkeypatch)
        assert http_guard._pending.get("alice") == 1
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert releases == 1
    assert expose_api.session_manager.sessions == {}
    assert [driver.terminated for driver in drivers] == [True]
    assert "alice" not in http_guard._pending


def _empty_digest() -> str:
    return hashlib.sha256(b"").hexdigest()


@pytest.mark.parametrize("authorization", [None, "Bearer ", "Bearer s3cret-token-value"])
def test_an_empty_presented_credential_does_not_match_an_empty_digest(monkeypatch, client, authorization):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "sha256:" + _empty_digest())
    headers = {} if authorization is None else {"Authorization": authorization}

    response = client.get("/v1/keywords", headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated"


def test_a_named_key_of_the_empty_digest_does_not_match_a_missing_header(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:sha256:" + _empty_digest())

    missing = client.get("/v1/keywords")
    blank = client.get("/v1/keywords", headers={"Authorization": "Bearer "})

    assert missing.status_code == 401
    assert blank.status_code == 401


class _Held:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


def _frame(shot: str) -> dict:
    return {
        expose_api.KEY_SCREENSHOT: shot,
        expose_api.KEY_ELEMENTS: [],
        expose_api.KEY_SCREENSHOT_FAILED: False,
    }


async def test_a_workspace_stream_emits_a_changed_frame_and_skips_a_repeat(monkeypatch):
    session = _Held("ws-hash")
    monkeypatch.setitem(expose_api.session_manager.sessions, session.session_id, session)
    shots = iter(("one", "one", "two"))

    async def gather(_session, include_source=False, filter_config=None):
        return _frame(next(shots))

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(expose_api, "_gather_workspace_data", gather)
    monkeypatch.setattr(expose_api.asyncio, "sleep", no_wait)
    gen = expose_api.workspace_generator(session, 0)
    try:
        first = await gen.__anext__()
        second = await gen.__anext__()
    finally:
        await gen.aclose()

    assert "one" in first[expose_api.KEY_DATA]
    assert "two" in second[expose_api.KEY_DATA]
    assert "one" not in second[expose_api.KEY_DATA]


async def test_a_frame_captured_while_the_session_is_revoked_is_not_emitted(monkeypatch):
    session = _Held("ws-during")
    monkeypatch.setitem(expose_api.session_manager.sessions, session.session_id, session)
    entered, release = asyncio.Event(), asyncio.Event()

    async def gather(_session, include_source=False, filter_config=None):
        entered.set()
        await release.wait()
        return _frame("secret-frame")

    monkeypatch.setattr(expose_api, "_gather_workspace_data", gather)
    gen = expose_api.workspace_generator(session, 30)
    task = asyncio.create_task(gen.__anext__())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    except TimeoutError:
        task.cancel()
        raise AssertionError("workspace capture did not start") from None
    expose_api.session_manager.sessions.pop(session.session_id)
    release.set()
    with pytest.raises(StopAsyncIteration):
        await task
    await gen.aclose()

    assert session.session_id not in expose_api.workspace_hashes


async def test_a_frame_is_discarded_when_revocation_lands_before_it_is_emitted(monkeypatch):
    session = _Held("ws-before")
    monkeypatch.setitem(expose_api.session_manager.sessions, session.session_id, session)

    async def gather(_session, include_source=False, filter_config=None):
        return _frame("late-frame")

    def revoke() -> None:
        expose_api.session_manager.sessions.pop(session.session_id, None)

    monkeypatch.setattr(expose_api, "_gather_workspace_data", gather)
    monkeypatch.setattr(expose_api, "_before_workspace_emit", revoke)
    gen = expose_api.workspace_generator(session, 30)
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()
    await gen.aclose()

    assert session.session_id not in expose_api.workspace_hashes


def _blocking_quit(monkeypatch, started: threading.Event, release: threading.Event) -> list[int]:
    calls: list[int] = []

    class _Driver:
        def terminate(self) -> None:
            calls.append(1)
            started.set()
            assert release.wait(5)

    def get_driver(_self):
        return InstanceFallback([_Driver()])

    monkeypatch.setattr(OpticsBuilder, "get_driver", get_driver)
    return calls


def test_revocation_drops_the_session_before_a_blocked_driver_quit_returns(monkeypatch, client):
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    calls = _blocking_quit(monkeypatch, started, release)
    monkeypatch.setattr(expose_api, "_on_revoke_closed", closed.set)
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    response = client.post(
        "/v1/sessions/start", json={"driver_sources": ["appium"]}, headers=_bearer(alice),
    )
    assert response.status_code == 200
    session_id = response.json()["session_id"]
    _use_keys(monkeypatch, bob=bob)
    try:
        health = client.get("/health")
        assert health.status_code == 200
        assert started.wait(5)
        assert expose_api.session_manager.get_session(session_id) is None
        assert client.get("/health").status_code == 200
        assert client.get("/v1/keywords", headers=_bearer(bob)).status_code == 200
        assert calls == [1]
    finally:
        release.set()
    assert closed.wait(5)
    expose_api.session_manager.terminate_session(session_id)
    assert calls == [1]


def test_a_driver_quit_error_during_revocation_still_frees_the_session(monkeypatch, client, internal_log):
    class _Driver:
        def terminate(self) -> None:
            raise RuntimeError("quit failed")

    monkeypatch.setattr(OpticsBuilder, "get_driver", lambda _self: InstanceFallback([_Driver()]))
    closed = threading.Event()
    monkeypatch.setattr(expose_api, "_on_revoke_closed", closed.set)
    _install_launch(monkeypatch)
    alice, bob = http_guard.new_token(), http_guard.new_token()
    _use_keys(monkeypatch, alice=alice, bob=bob)
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    session_id = client.post(
        "/v1/sessions/start", json={"driver_sources": ["appium"]}, headers=_bearer(alice),
    ).json()["session_id"]
    _use_keys(monkeypatch, bob=bob)

    assert client.get("/health").status_code == 200
    assert closed.wait(5)

    assert expose_api.session_manager.get_session(session_id) is None
    assert "alice" not in http_guard._pending
    assert any("quit failed" in message for _level, message in internal_log)
    retry = client.post("/v1/sessions/start", json={}, headers=_bearer(bob))
    assert retry.status_code == 200


async def test_revocation_during_an_abandoned_publish_closes_the_driver_once(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = _blocking_quit(monkeypatch, started, release)
    hold, go = threading.Event(), threading.Event()
    abandoned, done, closed = threading.Event(), threading.Event(), threading.Event()

    def published() -> None:
        hold.set()
        assert go.wait(5)

    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
    alice = http_guard.new_token()
    _use_keys(monkeypatch, alice=alice)
    _install_launch(monkeypatch)
    monkeypatch.setattr(expose_api, "_on_published", published)
    monkeypatch.setattr(expose_api, "_on_start_abandoned", abandoned.set)
    monkeypatch.setattr(expose_api, "_on_cleanup_done", done.set)
    monkeypatch.setattr(expose_api, "_on_revoke_closed", closed.set)
    marker = http_guard._caller.set("alice")
    first = asyncio.create_task(
        expose_api.create_session(expose_api.SessionConfig(driver_sources=["appium"])),
    )
    http_guard._caller.reset(marker)
    try:
        assert await asyncio.to_thread(hold.wait, 5)
        assert len(expose_api.session_manager.sessions) == 1
        first.cancel()
        assert await asyncio.to_thread(abandoned.wait, 5)
        _use_keys(monkeypatch, bob=http_guard.new_token())
        http_guard._refresh()
        assert expose_api.session_manager.sessions == {}
        go.set()
        assert started.wait(5)
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
        assert await asyncio.to_thread(closed.wait, 5)
    finally:
        go.set()
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert calls == [1]
    assert "alice" not in http_guard._pending
