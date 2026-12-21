import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard, session_owners
from optics_framework.common.config_handler import Config
from optics_framework.common.session_manager import Session
from optics_framework.common.error import Code, OpticsError

ALICE = {"Authorization": "Bearer tok-alice-1"}
BOB = {"Authorization": "Bearer tok-bob-2"}


@pytest.fixture(autouse=True)
def fresh_owners(monkeypatch):
    monkeypatch.setattr(session_owners, "_owners", {})
    monkeypatch.setattr(session_owners, "_starting", {})
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
    monkeypatch.delenv(session_owners.ENV_MAX_SESSIONS, raising=False)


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


@pytest.fixture
def slow_starts(devices, monkeypatch):
    """Each start holds its session open until ``release`` is set; ``creating`` says one is opening."""
    creating, release = threading.Event(), threading.Event()
    create = expose_api.session_manager.create_session

    def slow_create(config, **kwargs):
        creating.set()
        release.wait(10)
        return create(config, **kwargs)

    monkeypatch.setattr(expose_api.session_manager, "create_session", slow_create)
    return creating, release


def _start(client, headers):
    return client.post("/v1/sessions/start", json={}, headers=headers)


def _asgi_client():
    # Concurrent requests to the app in one event loop, which TestClient cannot send.
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=expose_api.app), base_url="http://localhost")


def test_named_tokens_map_each_token_to_its_caller(monkeypatch):
    # Split at the first colon, so a token may hold one; blank entries, as after a trailing comma, are skipped.
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, " alice:tok-alice-1 , ci:tok:with-colon,")
    assert http_guard.api_callers() == {"tok-alice-1": "alice", "tok:with-colon": "ci"}


@pytest.mark.parametrize("value", [
    "alice:", ":tok-alice-1", "alice:tok-alice-1,alice:tok-other-3", "alice:tok-twice-4,bob:tok-twice-4", ",",
], ids=["no token", "no name", "a name twice", "a token twice", "a comma"])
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
    ("Bearer ", "/v1/keywords", 401),
    ("Bearer tok-wrong", "/v1/keywords", 401),
    ("Bearer tok-alice-1", "/v1/keywords", 200),
    ("Bearer tok-bob-2", "/v1/keywords", 200),
], ids=["empty token", "wrong token", "alice", "bob"])
def test_named_tokens_let_in_only_their_callers(callers, client, authorization, path, status):
    resp = client.get(path, headers={"Authorization": authorization})
    assert resp.status_code == status
    if status == 401:
        assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_a_malformed_token_list_refuses_every_request_but_the_health_check(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:")
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer "}).status_code == 500
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_but_set_shared_token_is_misconfigured_not_turned_off(monkeypatch, client, value):
    # An empty template expansion must not silently turn authentication off, as a nameless
    # OPTICS_API_TOKENS list already refuses; the health check stays open for probes.
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, value)
    with pytest.raises(OpticsError) as err:
        http_guard.api_token()
    assert err.value.code == Code.E0501
    assert client.get("/v1/keywords").status_code == 500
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
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    assert _start(client, ALICE).status_code == 200

    refused = _start(client, ALICE)
    assert refused.status_code == 429
    assert "'alice'" in refused.json()["detail"]
    assert _start(client, BOB).status_code == 200


@pytest.mark.parametrize("ending", ["stop route", "server"])
def test_an_ended_session_frees_its_place(callers, client, devices, monkeypatch, ending):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    session_id = _start(client, ALICE).json()["session_id"]
    if ending == "stop route":
        assert client.delete(f"/v1/sessions/{session_id}/stop", headers=ALICE).status_code == 200
    else:
        expose_api.session_manager.terminate_session(session_id)
    assert _start(client, ALICE).status_code == 200


def test_two_starts_at_once_cannot_both_pass_the_limit(slow_starts, devices, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    creating, release = slow_starts

    async def both():
        async with _asgi_client() as http:
            first = asyncio.ensure_future(http.post("/v1/sessions/start", json={}))
            await asyncio.to_thread(creating.wait, 10)
            # The first start is still opening its session: the second one must not slip past the limit meanwhile.
            second = await http.post("/v1/sessions/start", json={})
            release.set()
            return (await first).status_code, second.status_code

    assert asyncio.run(both()) == (200, 429)
    assert len(devices) == 1


def test_a_start_its_caller_abandons_ends_its_late_session_and_only_then_gives_its_place_back(
    slow_starts, devices, monkeypatch,
):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    creating, release = slow_starts

    async def abandon_then_start():
        async with _asgi_client() as http:
            abandoned = asyncio.ensure_future(http.post("/v1/sessions/start", json={}))
            await asyncio.to_thread(creating.wait, 10)
            abandoned.cancel()
            while_opening = await http.post("/v1/sessions/start", json={})
            release.set()
            server_work = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            await asyncio.gather(*server_work, return_exceptions=True)
            return while_opening.status_code, (await http.post("/v1/sessions/start", json={})).status_code

    assert asyncio.run(abandon_then_start()) == (429, 200)
    late, current = devices
    assert expose_api.session_manager.get_session(late) is None
    assert expose_api.session_manager.get_session(current) is not None


def test_a_start_that_fails_gives_its_place_back(client, devices, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    create = expose_api.session_manager.create_session
    attempts = []

    def fails_once(config, **kwargs):
        attempts.append(config)
        if len(attempts) == 1:
            raise RuntimeError("no device answers")
        return create(config, **kwargs)

    monkeypatch.setattr(expose_api.session_manager, "create_session", fails_once)
    assert _start(client, {}).status_code == 500
    assert _start(client, {}).json()["session_id"] == devices[0]


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_a_bad_session_limit_stops_the_server_at_start_and_fails_closed_after(monkeypatch, client, devices, value):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, value)
    with pytest.raises(OpticsError) as err, TestClient(expose_api.app):
        pass
    assert err.value.code == Code.E0501
    # Changed under a running server, it refuses starts as the server's fault, not the caller's.
    assert _start(client, {}).status_code == 500
    assert devices == []


def test_a_launch_that_fails_ends_the_session_and_forgets_its_owner(callers, client, devices, monkeypatch):
    async def launch_fails(session_id, request):
        raise RuntimeError("the app did not open")

    monkeypatch.setattr(expose_api, "execute_keyword", launch_fails)
    assert _start(client, ALICE).status_code == 500
    (session_id,) = devices
    assert expose_api.session_manager.get_session(session_id) is None
    assert session_owners.owner_of(session_id) is None


def test_a_local_stdio_server_has_no_session_limit(client, devices, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    assert [_start(client, {}).status_code for _ in range(2)] == [200, 200]


@pytest.fixture
def group(devices, monkeypatch):
    """A start with a devices block opens one group of two member sessions; ``devices`` ends the group at teardown."""
    one_session = expose_api.session_manager.create_session  # the ``devices`` stand-in, which also records the id

    def create_group(config, **kwargs):
        group_id = one_session(config)
        group_session = expose_api.session_manager.get_session(group_id)
        for name in ("a", "b"):
            member = Session(f"{group_id}-{name}", Config(), None, None, None, None, reports=False)
            member.group, member.device = group_session, name
            group_session.devices[name] = member
        return group_id

    monkeypatch.setattr(expose_api.session_manager, "create_session", create_group)
    monkeypatch.setattr(Session, "connect", lambda self, connected=lambda: None: None)
    return {"devices": {name: {"driver_sources": ["appium"]} for name in ("a", "b")}}


def _start_group(client, headers, body):
    return client.post("/v1/sessions/start", json=body, headers=headers)


def test_a_start_with_several_devices_counts_once_against_the_limit(callers, client, group, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "2")
    assert _start_group(client, ALICE, group).status_code == 200
    # One group of two members is one place, so a second start still fits and a third does not.
    assert _start_group(client, ALICE, group).status_code == 200
    assert _start_group(client, ALICE, group).status_code == 429


def test_the_owner_of_a_group_stays_until_its_last_member_ends(callers, client, group, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    started = _start_group(client, ALICE, group).json()
    group_id = started["session_id"]
    first, second = (device["session_id"] for device in started["devices"].values())

    # The caller reaches each member, another caller reaches none.
    assert client.get(f"/v1/sessions/{second}/variables", headers=ALICE).status_code == 200
    assert client.get(f"/v1/sessions/{first}/variables", headers=BOB).status_code == 404

    assert client.delete(f"/v1/sessions/{first}/stop", headers=ALICE).status_code == 200
    assert session_owners.owner_of(group_id) == "alice"
    assert client.get(f"/v1/sessions/{second}/variables", headers=ALICE).status_code == 200
    assert _start_group(client, ALICE, group).status_code == 429

    assert client.delete(f"/v1/sessions/{second}/stop", headers=ALICE).status_code == 200
    assert session_owners.owner_of(group_id) is None
    assert _start_group(client, ALICE, group).status_code == 200


def test_a_group_whose_launch_fails_partway_gives_its_place_back(callers, client, group, devices, monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    calls = []

    async def second_device_fails(session_id, request):
        calls.append(session_id)
        if len(calls) == 2:
            raise RuntimeError("the second device did not open")
        return SimpleNamespace(data={"result": "driver-1"})

    monkeypatch.setattr(expose_api, "execute_keyword", second_device_fails)
    assert _start_group(client, ALICE, group).status_code == 500
    (group_id,) = devices
    assert expose_api.session_manager.get_session(group_id) is None
    assert session_owners.owner_of(group_id) is None
    assert session_owners._owners == {}  # no member id is left holding a place either

    monkeypatch.setattr(expose_api, "execute_keyword", lambda session_id, request: _launched())
    assert _start_group(client, ALICE, group).status_code == 200


async def _launched():
    return SimpleNamespace(data={"result": "driver-1"})
