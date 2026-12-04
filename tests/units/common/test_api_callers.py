import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError

ALICE = {"Authorization": "Bearer tok-alice-1"}
BOB = {"Authorization": "Bearer tok-bob-2"}


@pytest.fixture(autouse=True)
def fresh_owners(monkeypatch):
    monkeypatch.setattr(expose_api, "_session_owners", {})
    monkeypatch.setattr(expose_api, "_starting", {})
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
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
    "alice:", ":tok-alice-1", "alice", "alice:tok-alice-1,alice:tok-other-3", "alice:tok-twice-4,bob:tok-twice-4",
    ",", " , ",
], ids=["no token", "no name", "no colon", "a name twice", "a token twice", "a comma", "commas and spaces"])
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


@pytest.mark.parametrize("value", ["alice:", " , "], ids=["no token", "only separators"])
def test_a_malformed_token_list_refuses_every_request_but_the_health_check(monkeypatch, client, value):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, value)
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


def test_two_starts_at_once_cannot_both_pass_the_limit(slow_starts, devices, monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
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
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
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
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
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


@pytest.mark.parametrize("value", ["0", "-1", "two", "1.5"])
def test_a_bad_session_limit_stops_the_server_at_start_and_fails_closed_after(monkeypatch, client, devices, value):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, value)
    with pytest.raises(OpticsError) as err, TestClient(expose_api.app):
        pass
    assert err.value.code == Code.E0501
    # Changed under a running server, it refuses starts as the server's fault, not the caller's.
    assert _start(client, {}).status_code == 500
    assert devices == []


def test_optics_mcp_behind_the_token_guard_is_neither_capped_nor_split_by_caller(callers, devices, monkeypatch):
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")

    async def start(_request):
        return JSONResponse({"id": (await expose_api.create_session(expose_api.SessionConfig())).session_id})

    async def stop(request):
        await expose_api.delete_session(request.path_params["session_id"])
        return JSONResponse({})

    # Like the HTTP MCP server: its own app, the token guard in front, the session functions called in process.
    mcp = TestClient(Starlette(
        routes=[Route("/start", start, methods=["POST"]), Route("/stop/{session_id}", stop, methods=["POST"])],
        middleware=[Middleware(http_guard.TokenGuard)],
    ))
    first, second = (mcp.post("/start", headers=ALICE).json()["id"] for _ in range(2))
    # MCP's idle sweep ends any client's session from whichever request runs it.
    assert mcp.post(f"/stop/{first}", headers=BOB).status_code == 200
    assert expose_api.session_manager.get_session(first) is None
    assert expose_api.session_manager.get_session(second) is not None


def test_callers_cannot_export_migrate_or_hijack_import_other_callers_sessions(callers, client, tmp_path, monkeypatch):
    from optics_framework.common.factories import DeviceFactory
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.models import SessionState, SessionStatus
    from optics_framework.common.session_manager import InMemorySessionStore, SessionManager

    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
    store = InMemorySessionStore()
    mgr = SessionManager(store=store, instance_id="inst-caller-iso")
    monkeypatch.setattr(expose_api, "session_manager", mgr)

    class _FakeMigDriver:
        NAME = "appium"
        supports_session_migration = True

        def terminate(self):
            return None

        def detach(self):
            return None

        def get_driver_session_id(self):
            return "drv-caller"

        def get_reattach_params(self):
            return {"reattach_handle": "h-caller", "endpoint": "http://127.0.0.1:4723"}

        def reattach(self, *_a, **_kw):
            return self

    monkeypatch.setattr(
        DeviceFactory,
        "get_driver",
        classmethod(lambda cls, *_a, **_kw: InstanceFallback([_FakeMigDriver()])),
    )

    async def _fake_launch(session_id, request):
        return SimpleNamespace(data={"result": "drv-caller"})

    monkeypatch.setattr(expose_api, "execute_keyword", _fake_launch)
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda _cfg: None)

    started = client.post(
        "/v1/sessions/start",
        json={"driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723", "capabilities": {"headers": {"Authorization": "Bearer secret"}}}}]},
        headers=ALICE,
    )
    assert started.status_code == 200, started.text
    sid = started.json()["session_id"]

    assert client.post(f"/v1/sessions/{sid}/export", headers=BOB).status_code == 404
    assert client.post(f"/v1/sessions/{sid}/migrate", headers=BOB).status_code == 404

    exp_alice = client.post(f"/v1/sessions/{sid}/export", headers=ALICE)
    assert exp_alice.status_code == 200, exp_alice.text

    mig_alice = client.post(f"/v1/sessions/{sid}/migrate", headers=ALICE)
    assert mig_alice.status_code == 200, mig_alice.text
    migrated_payload = mig_alice.json()

    rehydrate_calls = []
    orig_rehydrate = mgr.get_or_rehydrate
    monkeypatch.setattr(mgr, "get_or_rehydrate", lambda s: rehydrate_calls.append(s) or orig_rehydrate(s))

    second_alice = _start(client, ALICE)
    assert second_alice.status_code == 200, second_alice.text
    assert rehydrate_calls == []
    second_sid = second_alice.json()["session_id"]
    assert client.delete(f"/v1/sessions/{second_sid}/stop", headers=ALICE).status_code == 200

    assert client.post("/v1/sessions/import", json=migrated_payload, headers=BOB).status_code == 404

    imp_alice = client.post("/v1/sessions/import", json=migrated_payload, headers=ALICE)
    assert imp_alice.status_code == 200, imp_alice.text

    other_state = SessionState(
        session_id="sid-bob-new",
        status=SessionStatus.DETACHED,
        config=Config(driver_sources=[], execution_output_path=str(tmp_path / "out-other")).model_dump(),
    ).model_dump()
    assert client.post("/v1/sessions/import", json=other_state, headers=ALICE).status_code == 429
    assert client.post("/v1/sessions/import", json=other_state, headers=BOB).status_code == 200

    assert client.post(f"/v1/sessions/{sid}/export", headers=BOB).status_code == 404
    assert client.delete(f"/v1/sessions/{sid}/stop", headers=BOB).status_code == 404
    assert client.delete(f"/v1/sessions/{sid}/stop", headers=ALICE).status_code == 200
    assert client.delete("/v1/sessions/sid-bob-new/stop", headers=BOB).status_code == 200
