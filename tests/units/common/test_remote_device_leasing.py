import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api


def test_rest_accepts_a_profile_reference(monkeypatch):
    monkeypatch.setenv("OPTICS_API_TOKENS", "alice:fixture-alice-token")
    with TestClient(expose_api.app) as client:
        reply = client.post(
            "/v1/sessions/start",
            json={"devices": {"phone": {"lease": "approved-phone"}}},
            headers={"Authorization": "Bearer fixture-alice-token"},
        )
    assert reply.status_code == 404, reply.json()


@pytest.mark.asyncio
async def test_mcp_accepts_a_profile_reference():
    pytest.importorskip("fastmcp")
    from fastmcp import Client
    from optics_framework.helper.mcp_server import build_server

    async with Client(build_server("core")) as client:
        reply = await client.call_tool(
            "start_session", {"devices": {"phone": {"lease": "approved-phone"}}}, raise_on_error=False,
        )
    assert reply.is_error
    assert "requires a named API token" in reply.content[0].text


class Hub(BaseHTTPRequestHandler):
    def respond(self):
        state = self.server.cloud
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        state.calls.append((self.command, self.path, json.loads(body) if body else None))
        value = None
        status = 200
        if self.path.endswith("/plan.json"):
            return self.observe_plan(state)
        elif self.path.endswith("/devices.json"):
            value = [{"os": "android", "device": "Fixture Phone", "os_version": "13.0"}]
        elif self.command == "POST" and self.path == "/session":
            return self.open_device(state)
        elif self.command == "DELETE":
            return self.delete_device(state)
        elif self.path.endswith("/window/rect"):
            state.window.set()
            if state.hold_window:
                state.resume_window.wait(5)
            value = {"value": {"x": 0, "y": 0, "width": 1080, "height": 2340}}
        elif self.path.endswith("/contexts"):
            value = {"value": ["NATIVE_APP", "CHROMIUM"]}
        else:
            value = {"value": None}
        self.reply(status, value)

    def observe_plan(self, state):
        team = self.path.startswith("/team/")
        if state.hold_plan and team:
            state.plan.set()
            state.resume_plan.wait(5)
        running, limit = (state.running, state.plan_limit) if team else (0, 1)
        self.reply(state.plan_status, {
            "parallel_sessions_running": running, "parallel_sessions_max_allowed": limit,
            "team_parallel_sessions_max_allowed": limit, "queued_sessions": 0,
        })

    def open_device(self, state):
        if state.create_failure == "refused":
            return self.reply(500, {"value": {"error": "session not created", "message": "fixture refusal"}})
        if state.create_failure == "lost":
            self.close_connection = True
            return
        state.sequence += 1
        sid = f"fixture-{state.sequence}"
        state.live.add(sid)
        state.create.set()
        if state.hold_create and state.sequence == 1:
            state.resume_create.wait(5)
        self.reply(200, {"value": {"sessionId": sid, "capabilities": {"platformName": "Android", "browserName": "Chrome"}}})

    def delete_device(self, state):
        state.delete.set()
        if state.hold_delete:
            state.resume_delete.wait(5)
        status = state.delete_status
        if status == 200:
            state.live.discard(self.path.rsplit("/", 1)[1])
        self.reply(status, {"value": None})

    def reply(self, status, value):
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = respond

    def log_message(self, *_args):
        pass

@pytest.fixture
def cloud(monkeypatch, tmp_path):
    state = SimpleNamespace(
        calls=[], live=set(), create=threading.Event(), resume_create=threading.Event(), hold_create=False,
        window=threading.Event(), resume_window=threading.Event(), hold_window=False, delete_status=200,
        plan_status=200, running=0, plan_limit=1, sequence=0, create_failure=None,
        plan=threading.Event(), resume_plan=threading.Event(), hold_plan=False,
        delete=threading.Event(), resume_delete=threading.Event(), hold_delete=False,
    )

    with ThreadingHTTPServer(("127.0.0.1", 0), Hub) as server:
        server.cloud = state
        state.url = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("OPTICS_API_TOKENS", "alice:fixture-alice-token,bob:fixture-bob-token")
        path = tmp_path / "profiles.json"

        def profile(account, callers):
            return {"account": account, "callers": callers, "device": {
                "lease": {"provider": "browserstack", "api": state.url + "/" + account},
                "driver_sources": [{"appium": {"enabled": True, "url": state.url, "capabilities": {
                    "platformName": "Android", "browserName": "Chrome",
                    "bstack:options": {"deviceName": "Fixture Phone", "userName": account, "accessKey": "secret-fixture-key"},
                }}}],
            }}

        path.write_text(json.dumps({
            "accounts": {"team": 3, "separate": 1},
            "profiles": {"alice-phone": profile("team", ["alice"]), "bob-phone": profile("team", ["bob"]),
                         "other-account": profile("separate", ["bob"])},
        }))
        monkeypatch.setenv("OPTICS_REMOTE_LEASE_PROFILES", str(path))
        try:
            yield state
        finally:
            state.resume_create.set()
            state.resume_window.set()
            state.resume_plan.set()
            state.resume_delete.set()
            server.shutdown()
            worker.join(timeout=5)


def _auth(caller):
    return {"Authorization": f"Bearer fixture-{caller}-token"}


def _request(profile):
    return {"devices": {"phone": {"lease": profile}}}


def _start(client, caller, profile):
    return client.post("/v1/sessions/start", json=_request(profile), headers=_auth(caller))


def _stop(client, caller, sid):
    return client.delete(f"/v1/sessions/{sid}/stop", headers=_auth(caller))


def test_shared_account_reserves_before_provider_counts_and_other_account_can_start(cloud):
    from concurrent.futures import ThreadPoolExecutor

    cloud.hold_create = True
    cloud.running, cloud.plan_limit = 1, 2
    with TestClient(expose_api.app) as client, ThreadPoolExecutor() as workers:
        first = workers.submit(_start, client, "alice", "alice-phone")
        try:
            assert cloud.create.wait(3)
            refused = _start(client, "bob", "bob-phone")
            assert refused.status_code == 503, refused.json()
            assert refused.json()["detail"]["code"] == "E0107"
            assert refused.headers["Retry-After"]
            assert [path for method, path, _ in cloud.calls if method == "POST"] == ["/session"]
            assert [path for _, path, _ in cloud.calls if path.endswith("/plan.json")] == ["/team/plan.json"] * 2
            other = workers.submit(_start, client, "bob", "other-account")
            # Only the first create is held, so the other account must return before it.
            separate = other.result(timeout=4)
            assert separate.status_code == 200, separate.json()
        finally:
            cloud.resume_create.set()
        started = first.result(timeout=5)
        assert started.status_code == 200, started.json()
        sid = started.json()["devices"]["phone"]["session_id"]
        assert _stop(client, "bob", sid).status_code == 404
        assert _stop(client, "alice", sid).status_code == 200
        assert _start(client, "bob", "bob-phone").status_code == 200
    assert not cloud.live
    assert sorted(path for method, path, _ in cloud.calls if method == "DELETE") == [
        "/session/fixture-1", "/session/fixture-2", "/session/fixture-3",
    ]


def test_release_failure_keeps_identity_until_provider_confirms(cloud):
    with TestClient(expose_api.app) as client:
        start = _start(client, "alice", "alice-phone")
        assert start.status_code == 200, start.json()
        sid = start.json()["session_id"]
        cloud.delete_status = 500
        stopped = _stop(client, "alice", sid)
        assert stopped.json()["detail"]["code"] == "E0103"
        assert _stop(client, "alice", sid).status_code == 404
        cloud.delete_status = 200
        reused = _start(client, "bob", "bob-phone")
        assert reused.status_code == 200, reused.json()
        assert cloud.live == {"fixture-2"}
    assert [path for method, path, _ in cloud.calls if method == "DELETE"] == [
        "/session/fixture-1", "/session/fixture-1", "/session/fixture-1", "/session/fixture-2",
    ]


def test_policy_checks_before_provider_calls_and_direct_start_still_works(cloud):
    with TestClient(expose_api.app) as client:
        assert _start(client, "bob", "alice-phone").json() == _start(client, "bob", "missing").json()
        for devices in [
            {"phone": {"lease": "alice-phone", "driver_sources": ["appium"]}},
            {"phone": {"lease": "alice-phone"}, "other": {"lease": "alice-phone"}},
            {"phone": {"lease": "alice-phone"}, "other": {"driver_sources": ["appium"]}},
        ]:
            result = client.post("/v1/sessions/start", json={"devices": devices}, headers=_auth("alice"))
            assert result.json()["detail"]["code"] == "E0503"
        assert not cloud.calls
        direct = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": {
            "enabled": True, "url": cloud.url, "capabilities": {"platformName": "Android", "browserName": "Chrome"},
        }}]}, headers=_auth("alice"))
        assert direct.status_code == 200, direct.json()
        assert _stop(client, "alice", direct.json()["session_id"]).status_code == 200
    assert not any(path.endswith("/plan.json") for _, path, _ in cloud.calls)


@pytest.mark.asyncio
async def test_named_http_mcp_clients_can_lease_and_return_a_device(cloud):
    import asyncio
    import socket

    pytest.importorskip("fastmcp")
    import uvicorn
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from optics_framework.common.http_guard import http_guards
    from optics_framework.helper.mcp_server import build_server

    mcps = build_server("core").http_app(middleware=http_guards(open_paths=frozenset()))
    ready = asyncio.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        server = Server(uvicorn.Config(mcps, log_level="error"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            async with (Client(StreamableHttpTransport(url, headers=_auth("alice"))) as alice,
                        Client(StreamableHttpTransport(url, headers=_auth("bob"))) as bob):
                args = _request("alice-phone")
                hidden = await bob.call_tool("start_session", args, raise_on_error=False)
                assert hidden.is_error
                assert "profile not found" in hidden.content[0].text
                assert not cloud.calls
                started = await alice.call_tool("start_session", args)
                sid = started.content[0].text.split()[1]
                refused = await bob.call_tool("start_session", _request("bob-phone"), raise_on_error=False)
                assert refused.is_error
                assert "E0107" in refused.content[0].text
                forbidden = await bob.call_tool("terminate_session", {"session_id": sid}, raise_on_error=False)
                assert forbidden.is_error
                await alice.call_tool("terminate_session", {"session_id": sid})
                started = await bob.call_tool("start_session", _request("bob-phone"))
                await bob.call_tool("terminate_session", {"session_id": started.content[0].text.split()[1]})
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 5)
    assert not cloud.live


@pytest.mark.asyncio
@pytest.mark.parametrize("after_id", [False, True], ids=["create-in-flight", "id-already-returned"])
async def test_rest_disconnect_closes_late_device_once(cloud, after_id):
    import asyncio
    import json

    cloud.hold_create = not after_id
    cloud.hold_window = after_id
    cloud.running, cloud.plan_limit = 1, 2
    body = json.dumps(_request("alice-phone")).encode()
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": body})
    consumed = asyncio.Event()
    replied = []

    async def receive():
        message = await messages.get()
        if message["type"] == "http.disconnect":
            consumed.set()
        return message

    async def send(message):
        replied.append(message)

    request = asyncio.create_task(expose_api.app({
        "type": "http", "method": "POST", "path": "/v1/sessions/start", "root_path": "", "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"authorization", b"Bearer fixture-alice-token")],
        "scheme": "http", "server": ("testserver", 80), "client": ("127.0.0.1", 1), "http_version": "1.1",
    }, receive, send))
    try:
        boundary = cloud.window if after_id else cloud.create
        assert await asyncio.to_thread(boundary.wait, 3)
        messages.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(consumed.wait(), 3)
        with TestClient(expose_api.app) as client:
            refused = await asyncio.to_thread(_start, client, "bob", "bob-phone")
            assert refused.status_code == 503, refused.json()
            assert not any(method == "DELETE" for method, _, _ in cloud.calls)
            cloud.resume_create.set()
            cloud.resume_window.set()
            await asyncio.wait_for(request, 5)
            assert replied[0]["status"] == 499
            assert not cloud.live
            again = await asyncio.to_thread(_start, client, "bob", "bob-phone")
            assert again.status_code == 200, again.json()
    finally:
        cloud.resume_create.set()
        cloud.resume_window.set()
        await asyncio.wait_for(request, 5)
    assert [path for method, path, _ in cloud.calls if method == "DELETE"] == [
        "/session/fixture-1", "/session/fixture-2",
    ]


def test_account_plan_observation_and_reservation_have_one_admission_gate(cloud):
    from concurrent.futures import ThreadPoolExecutor

    cloud.hold_plan = True
    with TestClient(expose_api.app) as client, ThreadPoolExecutor() as workers:
        first = workers.submit(_start, client, "alice", "alice-phone")
        try:
            assert cloud.plan.wait(3)
            same_account = workers.submit(_start, client, "bob", "bob-phone")
            refused = same_account.result(timeout=3)
            assert refused.json()["detail"]["code"] == "E0107"
            assert [path for _, path, _ in cloud.calls if path.endswith("/plan.json")] == ["/team/plan.json"]
            separate = workers.submit(_start, client, "bob", "other-account")
            assert separate.result(timeout=3).status_code == 200
        finally:
            cloud.resume_plan.set()
        assert first.result(timeout=5).status_code == 200


@pytest.mark.parametrize(("failure", "next_status", "code"), [
    ("refused", 200, None),
    ("lost", 500, "E0103"),
    ("plan", 200, None),
])
def test_failure_outcomes_distinguish_a_refusal_from_an_unidentified_create(cloud, failure, next_status, code):
    cloud.create_failure = failure
    if failure == "plan":
        cloud.plan_status = 502
    with TestClient(expose_api.app) as client:
        first = _start(client, "alice", "alice-phone")
        assert first.json()["detail"]["code"] == "E0102"
        assert [path for method, path, _ in cloud.calls if method == "POST"] == ([] if failure == "plan" else ["/session"])
        cloud.create_failure, cloud.plan_status = None, 200
        next_call = _start(client, "bob", "bob-phone")
        assert next_call.status_code == next_status, next_call.json()
        if code:
            assert next_call.json()["detail"]["code"] == code
            assert not any(method == "DELETE" for method, _, _ in cloud.calls)


def test_idle_cleanup_and_stop_share_one_provider_delete(cloud, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("OPTICS_SERVE_CLIENT_IDLE_S", "0.1")
    cloud.hold_delete = True
    with TestClient(expose_api.app) as client, ThreadPoolExecutor() as workers:
        start = _start(client, "alice", "alice-phone")
        assert start.status_code == 200, start.json()
        sid = start.json()["session_id"]
        try:
            assert cloud.delete.wait(3)
            assert _stop(client, "alice", sid).status_code == 404
            retry = workers.submit(_start, client, "bob", "bob-phone").result(timeout=3)
            assert retry.json()["detail"]["code"] == "E0103"
            assert [path for method, path, _ in cloud.calls if method == "DELETE"] == ["/session/fixture-1"]
        finally:
            cloud.resume_delete.set()
