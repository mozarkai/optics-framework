import asyncio
import json
import time
from types import SimpleNamespace

import pytest
import uvicorn

pytest.importorskip("fastmcp")

from fastapi.testclient import TestClient

from optics_framework.common.agent_core import AgentSession
from optics_framework.common import expose_api, http_guard, session_owners
from optics_framework.common.config_handler import Config
from optics_framework.common.error import OpticsError
from optics_framework.helper import mcp_server

ALICE = {"Authorization": "Bearer tok-alice-1"}
BOB = {"Authorization": "Bearer tok-bob-2"}
_ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(session_owners, "_owners", {})
    monkeypatch.setattr(session_owners, "_starting", {})
    monkeypatch.setattr(mcp_server, "_STATES", {})
    monkeypatch.setattr(mcp_server, "_ENDED", {})
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1,bob:tok-bob-2")
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")


@pytest.fixture
def devices(monkeypatch):
    """Real sessions without a device: each start opens an empty session, and the first screen read is skipped."""
    started = []
    real_create = expose_api.session_manager.create_session

    def create_session(config, **_):
        started.append(real_create(Config(), None, None, None, None))
        return started[-1]

    async def launch_app(session_id, request):
        return SimpleNamespace(data={"result": "driver-1"})

    async def new_slot(sid):
        return mcp_server._Slot(AgentSession(None, None, {}), None, owner=mcp_server._caller())

    async def first_look(sid, head):
        return mcp_server._reply(head)

    monkeypatch.setattr(expose_api.session_manager, "create_session", create_session)
    monkeypatch.setattr(expose_api, "execute_keyword", launch_app)
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda config: None)
    monkeypatch.setattr(mcp_server, "_new_slot", new_slot)
    monkeypatch.setattr(mcp_server, "_first_look", first_look)
    yield started
    for session_id in started:
        expose_api.session_manager.terminate_session(session_id)


@pytest.fixture
def http(monkeypatch):
    served = []

    async def serve(self, sockets=None):
        served.append(self.config.app)

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    mcp_server.run_mcp_server("http")
    with TestClient(served[0], base_url="http://127.0.0.1:8090") as client:
        yield client


def _rpc(client, headers, method, params, id_=2):
    resp = client.post("/mcp", headers=_ACCEPT | headers, json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params})
    body = resp.text
    data = next(line[5:] for line in body.splitlines() if line.startswith("data:")) if body.startswith("event") else body
    return resp, json.loads(data)


def _connect(client, token):
    init = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
    resp, _ = _rpc(client, token, "initialize", init, 1)
    headers = token | {"mcp-session-id": resp.headers["mcp-session-id"]}
    client.post("/mcp", headers=_ACCEPT | headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    return headers


def _tool(client, headers, name, **arguments):
    _, data = _rpc(client, headers, "tools/call", {"name": name, "arguments": arguments})
    result = data["result"]
    return result.get("isError", False), "\n".join(c["text"] for c in result["content"] if c["type"] == "text")


def _serve_refusal(headers):
    # What optics serve answers a caller that already runs its limit, for the MCP refusal to be compared with.
    # No `with`: leaving the app's lifespan would end every session.
    refused = TestClient(expose_api.app).post("/v1/sessions/start", json={}, headers=headers)
    assert refused.status_code == 429
    return refused.json()["detail"]


def test_a_caller_at_its_limit_is_refused_as_serve_refuses_it_and_ending_a_session_frees_its_place(http, devices):
    alice, other_alice, bob = _connect(http, ALICE), _connect(http, ALICE), _connect(http, BOB)
    assert _tool(http, alice, "start_session")[0] is False

    # The same caller on another connection: serve counts the session it started over MCP, and so does MCP.
    is_error, text = _tool(http, other_alice, "start_session")
    assert is_error
    assert _serve_refusal(ALICE).split("; stop one with")[0] in text
    assert "terminate_session" in text
    assert "DELETE" not in text
    assert len(devices) == 1

    assert _tool(http, bob, "start_session")[0] is False
    assert _tool(http, other_alice, "terminate_session")[0] is False
    assert _tool(http, other_alice, "start_session")[0] is False


def test_a_start_that_fails_after_the_session_opens_gives_its_place_back(http, devices, monkeypatch):
    opened = mcp_server._new_slot
    attempts = []

    async def fails_once(sid):
        attempts.append(sid)
        if len(attempts) == 1:
            raise RuntimeError("no screen")
        return await opened(sid)

    monkeypatch.setattr(mcp_server, "_new_slot", fails_once)
    alice = _connect(http, ALICE)
    assert _tool(http, alice, "start_session")[0] is True
    assert _tool(http, alice, "start_session")[0] is False
    assert expose_api.session_manager.get_session(attempts[0]) is None


def test_the_idle_sweep_ends_another_callers_session_and_frees_its_place(http, devices, monkeypatch):
    monkeypatch.setenv("OPTICS_MCP_SESSION_IDLE_S", "5")
    alice, bob = _connect(http, ALICE), _connect(http, BOB)
    _tool(http, alice, "start_session")
    sid = devices[0]
    monkeypatch.setattr(mcp_server._STATES[sid], "last_used", time.monotonic() - 60)
    # Bob's request runs the sweep. Ending Alice's session as Bob would answer 404 and leave her driver open.
    terminated, warned = [], []
    real_terminate = expose_api.session_manager.terminate_session
    monkeypatch.setattr(expose_api.session_manager, "terminate_session",
                        lambda session_id: (terminated.append(session_id), real_terminate(session_id))[1])
    monkeypatch.setattr(mcp_server.internal_logger, "warning", lambda *args, **_: warned.append(args))

    assert _tool(http, bob, "start_session")[0] is False
    assert terminated == [sid]
    assert warned == []
    assert expose_api.session_manager.get_session(sid) is None
    assert _tool(http, alice, "start_session")[0] is False


def test_an_ordinary_call_does_not_sweep_another_callers_idle_session(http, devices, monkeypatch):
    monkeypatch.setenv("OPTICS_MCP_SESSION_IDLE_S", "5")
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "")  # no server-wide limit: ordinary calls never pressure-sweep
    alice, bob = _connect(http, ALICE), _connect(http, BOB)
    _tool(http, alice, "start_session")
    sid = devices[0]
    monkeypatch.setattr(mcp_server._STATES[sid], "last_used", time.monotonic() - 60)
    terminated = []
    real_terminate = expose_api.session_manager.terminate_session
    monkeypatch.setattr(expose_api.session_manager, "terminate_session",
                        lambda session_id: (terminated.append(session_id), real_terminate(session_id))[1])

    _tool(http, bob, "observe")  # runs the sweep, but no start is pending and no limit is reached

    assert terminated == []
    assert expose_api.session_manager.get_session(sid) is not None


def test_an_ordinary_call_sweeps_at_capacity(http, devices, monkeypatch):
    monkeypatch.setenv("OPTICS_MCP_SESSION_IDLE_S", "5")
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "1")
    alice, bob = _connect(http, ALICE), _connect(http, BOB)
    _tool(http, alice, "start_session")
    sid = devices[0]
    monkeypatch.setattr(mcp_server._STATES[sid], "last_used", time.monotonic() - 60)
    terminated = []
    real_terminate = expose_api.session_manager.terminate_session
    monkeypatch.setattr(expose_api.session_manager, "terminate_session",
                        lambda session_id: (terminated.append(session_id), real_terminate(session_id))[1])

    _tool(http, bob, "observe")

    assert terminated == [sid]


@pytest.mark.parametrize(("tokens", "limit", "headers", "second_started"), [
    ("alice:tok-alice-1,bob:tok-bob-2", "", ALICE, True),
    ("", "1", {}, False),
], ids=["no limit set", "no named callers: the limit is the server's"])
def test_no_limit_or_no_named_callers(http, devices, monkeypatch, tokens, limit, headers, second_started):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, tokens)
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, limit)
    first, second = _connect(http, headers), _connect(http, headers)
    assert _tool(http, first, "start_session")[0] is False
    is_error, text = _tool(http, second, "start_session")
    assert (not is_error) is second_started
    assert second_started or text.startswith("This server already runs 1 of the 1 sessions")


@pytest.mark.parametrize("stdio", [False, True], ids=["http without named tokens", "stdio"])
def test_with_no_caller_a_session_is_reachable_by_its_own_later_calls(http, devices, monkeypatch, stdio):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "")
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "")
    monkeypatch.setattr(expose_api, "server_reads_allowed", stdio)
    client = _connect(http, {})
    assert _tool(http, client, "start_session")[0] is False
    sid = devices[0]
    assert _tool(http, client, "terminate_session", session_id=sid)[0] is False
    assert expose_api.session_manager.get_session(sid) is None


def test_a_cancelled_end_still_stops_the_session_and_frees_its_place_only_then(http, devices, monkeypatch):
    alice = _connect(http, ALICE)
    assert _tool(http, alice, "start_session")[0] is False
    sid = devices[0]

    async def cancelled(session_id):
        raise asyncio.CancelledError

    monkeypatch.setattr(expose_api, "delete_session", cancelled)
    end = mcp_server._end(sid)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(end)
    assert expose_api.session_manager.get_session(sid) is None
    assert session_owners.owner_of(sid) is None


def test_a_start_cancelled_in_the_sweep_leaves_no_session_and_no_pinned_place(http, devices, monkeypatch):
    async def cancelled(**_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(mcp_server, "_sweep", cancelled)
    start = mcp_server._start("appium", "", expose_api.SessionConfig())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(start)
    assert devices == []
    assert session_owners.reserve("alice", lambda sid: True, "x") is None


def test_a_start_with_a_server_wide_limit_takes_the_place_of_another_connections_idle_session(http, devices, monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "")
    monkeypatch.setenv("OPTICS_MCP_SESSION_IDLE_S", "5")
    first, second = _connect(http, {}), _connect(http, {})
    assert _tool(http, first, "start_session")[0] is False
    monkeypatch.setattr(mcp_server._STATES[devices[0]], "last_used", time.monotonic() - 60)

    assert _tool(http, second, "start_session")[0] is False
    assert expose_api.session_manager.get_session(devices[0]) is None


@pytest.mark.parametrize(("transport", "starts"), [("stdio", True), ("http", False)])
def test_a_bad_session_limit_stops_http_at_start_but_not_stdio(monkeypatch, transport, starts):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "0")
    ran = []

    async def serve(self, sockets=None):
        ran.append(True)

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    monkeypatch.setattr(mcp_server.FastMCP, "run", lambda self, **kwargs: ran.append(True))
    if starts:
        mcp_server.run_mcp_server(transport)
        assert ran == [True]
    else:
        with pytest.raises(OpticsError):
            mcp_server.run_mcp_server(transport)
        assert ran == []
