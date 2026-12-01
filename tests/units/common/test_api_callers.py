"""A shared ``optics serve``: each caller has its own token, sees only its own sessions and stays within a limit."""
import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError

ALICE = {"Authorization": "Bearer tok-alice-1"}
BOB = {"Authorization": "Bearer tok-bob-2"}


@pytest.fixture(autouse=True)
def fresh_owners(monkeypatch):
    """Each test starts with no sessions owned and no starts in flight."""
    monkeypatch.setattr(expose_api, "_session_owners", {})
    monkeypatch.setattr(expose_api, "_starting", {})
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(expose_api.ENV_MAX_SESSIONS, raising=False)


@pytest.fixture
def callers(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1, bob:tok-bob-2")


@pytest.fixture
def client():
    return TestClient(expose_api.app)


@pytest.fixture
def devices(monkeypatch):
    """The start route without a device: each session is real, its app launch is not. Yields the ids started."""
    real_create = expose_api.session_manager.create_session
    started = []

    def create_session(config, **_):
        started.append(real_create(Config(), None, None, None, None))
        return started[-1]

    async def launch_app(session_id, request):
        return SimpleNamespace(data={"result": "driver-1"})

    monkeypatch.setattr(expose_api.session_manager, "create_session", create_session)
    monkeypatch.setattr(expose_api, "execute_keyword", launch_app)
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda config: None)
    yield started
    for session_id in started:
        expose_api.session_manager.terminate_session(session_id)


def _start(client, headers):
    return client.post("/v1/sessions/start", json={}, headers=headers)


def test_named_tokens_map_each_token_to_its_caller(monkeypatch):
    # Split at the first colon, so a token may hold one; blank entries, as after a trailing comma, are skipped.
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, " alice:tok-alice-1 , ci:tok:with-colon,")
    assert http_guard.api_callers() == {"tok-alice-1": "alice", "tok:with-colon": "ci"}


@pytest.mark.parametrize("value", [
    "alice:", ":tok-alice-1", "alice", "alice:tok-alice-1,alice:tok-other-3", "alice:tok-twice-4,bob:tok-twice-4",
], ids=["no token", "no name", "no colon", "a name twice", "a token twice"])
def test_a_malformed_token_list_is_refused_without_showing_a_token(monkeypatch, value):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, value)
    with pytest.raises(OpticsError) as err:
        http_guard.api_callers()
    assert err.value.code == Code.E0501
    assert "tok-" not in str(err.value)


def test_a_shared_token_and_named_tokens_together_are_refused(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "tok-shared-5")
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1")
    with pytest.raises(OpticsError) as err:
        http_guard.api_callers()
    assert err.value.code == Code.E0501


@pytest.mark.parametrize(("authorization", "path", "status"), [
    (None, "/health", 200),
    (None, "/v1/keywords", 401),
    ("Bearer ", "/v1/keywords", 401),
    ("Bearer tok-wrong", "/v1/keywords", 401),
    ("Basic tok-alice-1", "/v1/keywords", 401),
    ("Bearer tok-alice-1", "/v1/keywords", 200),
    ("Bearer tok-bob-2", "/v1/keywords", 200),
], ids=["health check", "no credential", "empty token", "wrong token", "wrong scheme", "alice", "bob"])
def test_named_tokens_let_in_only_their_callers(callers, client, authorization, path, status):
    headers = {"Authorization": authorization} if authorization else {}
    resp = client.get(path, headers=headers)
    assert resp.status_code == status
    if status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_a_malformed_token_list_refuses_every_request_but_the_health_check(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:")
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer "}).status_code == 500
    assert client.get("/health").status_code == 200


def test_another_callers_session_is_not_found(callers, client, devices):
    session_id = _start(client, ALICE).json()["session_id"]
    not_found = client.get("/v1/sessions/missing/variables", headers=BOB)

    # To bob, alice's session answers exactly like one that does not exist, so its id tells him nothing.
    for resp in (client.get(f"/v1/sessions/{session_id}/variables", headers=BOB),
                 client.delete(f"/v1/sessions/{session_id}/stop", headers=BOB)):
        assert (resp.status_code, resp.json()) == (404, not_found.json())
    assert client.get(f"/v1/sessions/{session_id}/variables", headers=ALICE).status_code == 200
    assert client.delete(f"/v1/sessions/{session_id}/stop", headers=ALICE).status_code == 200


def test_a_caller_at_its_limit_is_refused_and_another_caller_is_not(callers, client, devices, monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
    assert _start(client, ALICE).status_code == 200

    refused = _start(client, ALICE)
    assert refused.status_code == 429
    assert "'alice'" in refused.json()["detail"]
    assert _start(client, BOB).status_code == 200


@pytest.mark.parametrize("ending", ["stop route", "server"])
def test_an_ended_session_frees_its_place(callers, client, devices, monkeypatch, ending):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
    session_id = _start(client, ALICE).json()["session_id"]
    if ending == "stop route":
        assert client.delete(f"/v1/sessions/{session_id}/stop", headers=ALICE).status_code == 200
    else:
        expose_api.session_manager.terminate_session(session_id)
    assert _start(client, ALICE).status_code == 200


def test_two_starts_at_once_cannot_both_pass_the_limit(devices, monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
    creating, release = threading.Event(), threading.Event()
    create = expose_api.session_manager.create_session

    def slow_create(config, **kwargs):
        creating.set()
        release.wait(10)
        return create(config, **kwargs)

    monkeypatch.setattr(expose_api.session_manager, "create_session", slow_create)

    async def both():
        first = asyncio.ensure_future(expose_api.create_session(expose_api.SessionConfig()))
        await asyncio.to_thread(creating.wait, 10)
        second = expose_api.create_session(expose_api.SessionConfig())
        # The first start is still opening its session: the second one must not slip past the limit meanwhile.
        with pytest.raises(HTTPException) as err:
            await second
        release.set()
        await first
        return err.value.status_code

    assert asyncio.run(both()) == 429
    assert len(devices) == 1


def test_a_start_that_fails_gives_its_place_back(devices, monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
    create = expose_api.session_manager.create_session
    attempts = []

    def fails_once(config, **kwargs):
        attempts.append(config)
        if len(attempts) == 1:
            raise RuntimeError("no device answers")
        return create(config, **kwargs)

    monkeypatch.setattr(expose_api.session_manager, "create_session", fails_once)
    failing_start = expose_api.create_session(expose_api.SessionConfig())
    with pytest.raises(HTTPException) as err:
        asyncio.run(failing_start)
    assert err.value.status_code == 500
    assert asyncio.run(expose_api.create_session(expose_api.SessionConfig())).session_id == devices[0]


@pytest.mark.parametrize("value", ["0", "-1", "two", "1.5"])
def test_a_session_limit_that_is_not_a_whole_number_from_1_is_refused(monkeypatch, value):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, value)
    with pytest.raises(OpticsError) as err:
        expose_api._max_sessions_per_caller()
    assert err.value.code == Code.E0501
