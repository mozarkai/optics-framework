import asyncio
import contextlib
import json
import os
import pathlib
import re
import signal
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

pytest.importorskip("fastmcp")

from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient
import fastmcp
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from optics_framework.common import expose_api, http_guard, server_ops, trajectory
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import (
    internal_logger,
    logging_manager,
)
from optics_framework.helper import feedback, mcp_server
from tests.units.fake_appium import AppiumServer


async def _no_screenshot():
    raise AssertionError("the test screen has no screenshot")


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    ("tool", "read_only", "idempotent"),
    [("get_text", True, True), ("get_logs", True, False), ("press_element", False, False)],
    ids=["read", "read_that_moves_a_cursor", "action"],
)
def test_full_toolset_hints_whether_a_keyword_tool_reads_and_repeats(tool, read_only, idempotent):
    async def hints():
        async with Client(mcp_server.build_server("full")) as client:
            return {t.name: t.annotations for t in await client.list_tools()}[tool]
    annotations = _run(hints())
    assert (annotations.read_only_hint, annotations.idempotent_hint) == (read_only, idempotent)


def test_stdio_logging_never_blocks_on_unread_stderr(monkeypatch):
    from rich.console import Console

    read_fd, write_fd = os.pipe()
    handler = logging_manager.internal_console_handler
    monkeypatch.setattr(handler, "console", Console(file=os.fdopen(write_fd, "w")))
    monkeypatch.setattr(mcp_server, "build_server", lambda _toolset: SimpleNamespace(run=lambda **_: None))
    original_handlers = list(internal_logger.handlers)
    try:
        mcp_server.run_mcp_server("stdio")
        flood = threading.Thread(
            target=lambda: [internal_logger.warning("x" * 1024) for _ in range(256)],
            daemon=True,
        )
        flood.start()
        flood.join(timeout=5)
        assert not flood.is_alive(), "logging blocked on a full stderr pipe"
    finally:
        def drain():
            while os.read(read_fd, 65536):
                pass

        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()  # releases whichever writer is blocked on the pipe
        logging_manager.stop_listeners()
        internal_logger.handlers[:] = original_handlers  # NOSONAR restored before the pipe below closes, not at teardown
        handler.console.file.close()
        drainer.join(timeout=5)
        os.close(read_fd)


_INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
_MCP_ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.mark.parametrize(("authorization", "path", "sent_to", "status"), [
    (None, "/mcp", "/mcp", 401),
    ("Bearer s3cret", "/mcp", "/mcp", 200),
    # Probe paths stay open without the token; MCP served at one of them, or at a path that takes one in, must not.
    (None, "/", "/", 401),
    (None, "/livez", "/livez", 401),
    (None, "/{name}", "/livez", 401),
], ids=["no credential", "right token", "no credential at /", "no credential at a probe path",
        "no credential at a probe path MCP's path template takes"])
def test_a_set_api_token_guards_the_http_transport(monkeypatch, authorization, path, sent_to, status):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")
    monkeypatch.setattr(fastmcp.settings, "streamable_http_path", path)
    headers = _MCP_ACCEPT | ({"Authorization": authorization} if authorization else {})
    with _served_http_app(monkeypatch) as client:
        assert client.post(sent_to, json=_INITIALIZE, headers=headers).status_code == status


def test_a_malformed_token_list_stops_the_http_transport_at_start(monkeypatch):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:")
    with pytest.raises(OpticsError) as err:
        _served_http_app(monkeypatch)
    assert err.value.code == Code.E0501


@pytest.mark.parametrize(("origin", "allowed", "exposed"), [
    ("https://tester.example", "https://tester.example", "Retry-After, mcp-session-id"),
    ("https://evil.example", None, None),
], ids=["listed_origin_is_allowed", "other_origin_is_not"])
def test_the_http_transport_answers_only_the_listed_cors_origins(monkeypatch, origin, allowed, exposed):
    monkeypatch.setenv(http_guard.ENV_CORS_ORIGINS, "https://tester.example")
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")
    preflight = {"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
    call = _MCP_ACCEPT | {"Origin": origin, "Authorization": "Bearer s3cret"}
    with _served_http_app(monkeypatch) as client:
        answered = client.options("/mcp", headers=preflight)
        initialized = client.post("/mcp", json=_INITIALIZE, headers=call)
    assert answered.headers.get("access-control-allow-origin") == allowed
    # A browser client reads its session id from this header, so CORS must expose it.
    assert initialized.headers.get("access-control-expose-headers") == exposed


@pytest.mark.parametrize(("allowed", "host", "status"), [
    ("*.example.com", "mcp.example.com:8090", 200),
    ("*.example.com", "example.org", 421),
], ids=["wildcard_host", "other_host"])
def test_the_http_transport_answers_the_allowed_host_patterns(monkeypatch, allowed, host, status):
    monkeypatch.setenv(http_guard.ENV_ALLOWED_HOSTS, allowed)
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    with _served_http_app(monkeypatch) as client:
        assert client.post("/mcp", json=_INITIALIZE, headers=_MCP_ACCEPT | {"Host": host}).status_code == status


def _served_http_app(monkeypatch, host="127.0.0.1"):
    served = []

    async def serve(self, sockets=None):
        served.append(self.config.app)
    # Only the socket loop is stubbed: the app is the one fastmcp built for uvicorn from run_mcp_server's arguments.
    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    mcp_server.run_mcp_server("http", host=host)
    return TestClient(served[0], base_url="http://127.0.0.1:8090")


PAGE = '<hierarchy><android.widget.TextView text="Welcome" bounds="[0,0][200,50]"/></hierarchy>'
TOKEN = {"Authorization": "Bearer s3cret"}


def _named_caller(monkeypatch):
    """A caller named by its token, allowed to the fake Appium host.

    A client on the stateless MCP protocol sends no mcp-session-id, so only a named token owns its sessions."""
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "tester:s3cret")
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _serving_http(agent):
    """Serve ``optics mcp --transport http`` on this thread while ``agent(base_url, stop)`` drives it from another.

    Only the serving thread takes signals, so the agent calls ``stop`` to send the server SIGTERM. Returns what the
    agent returned and the code the server exited with (None when it returned).
    """
    port, outcome, stopped, returned = _free_port(), {}, threading.Event(), threading.Event()

    def stop():
        if not stopped.is_set():
            stopped.set()
            signal.raise_signal(signal.SIGTERM)

    def drive():
        try:
            outcome["result"] = asyncio.run(agent(f"http://127.0.0.1:{port}", stop))
        except BaseException as e:  # NOSONAR the test thread reraises it below
            outcome["error"] = e
        finally:
            stop()
            # A SIGTERM sent before the server took over the handler is lost: resend it until the server returns.
            while "error" in outcome and not returned.wait(1):
                signal.raise_signal(signal.SIGTERM)

    # A SIGTERM after the server stopped must not end the test run.
    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    try:
        mcp_server.run_mcp_server("http", port=port, toolset="full")
        outcome["code"] = None
    except SystemExit as e:
        outcome["code"] = e.code
    finally:
        returned.set()
        driver.join(timeout=60)
        signal.signal(signal.SIGTERM, previous)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"], outcome["code"]


async def _answered(http, path: str, status: int) -> httpx.Response:
    """``path``'s first reply with ``status``, polled for up to 30 s."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with contextlib.suppress(httpx.TransportError):
            reply = await http.get(path)
            if reply.status_code == status:
                return reply
        await asyncio.sleep(0.05)
    pytest.fail(f"{path} never answered {status}")


async def _appium_session(client) -> str:
    started = await client.call_tool("start_session", {
        "driver": "appium", "url": "http://appium.test:4723", "capabilities": {"platformName": "Android"},
        "elements_sources": ["appium_find_element"],
    })
    return re.search(r"session (\S+)", started.content[0].text)[1]


def _keyword_runs(text: str, keyword: str) -> float:
    from prometheus_client.parser import text_string_to_metric_families

    return sum(sample.value for family in text_string_to_metric_families(text) for sample in family.samples
               if sample.name == "optics_keyword_duration_seconds_count"
               and sample.labels == {"keyword": keyword, "result": "pass"})


def test_an_http_mcp_server_answers_its_probes_without_the_token_it_asks_of_mcp_callers(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")

    async def agent(base, stop):
        async with httpx.AsyncClient(base_url=base) as http:
            live = await _answered(http, "/livez", 200)
            ready = await http.get("/readyz")
            refused = await http.post("/mcp", headers=_MCP_ACCEPT, json={})
            async with Client(StreamableHttpTransport(f"{base}/mcp", headers=TOKEN)) as client:
                tools = await client.list_tools()
        stop()
        return live, ready, refused, tools

    (live, ready, refused, tools), code = _serving_http(agent)

    assert (live.json(), ready.status_code, ready.json()) == ({"status": "alive"}, 200, {"status": "ready"})
    assert refused.status_code == 401
    assert "start_session" in {tool.name for tool in tools}
    # without OPTICS_DRAIN_TIMEOUT_S a SIGTERM stops the server at once, as before
    assert code == 0


def test_a_sigterm_lets_a_running_tool_call_finish_and_refuses_new_sessions_meanwhile(monkeypatch):
    timeout_s = 60
    monkeypatch.setenv(server_ops.ENV_DRAIN_TIMEOUT_S, str(timeout_s))
    _named_caller(monkeypatch)
    pressing, release = threading.Event(), threading.Event()
    device = AppiumServer({"press_keycode": lambda *_: (pressing.set(), release.wait(30))}, page=PAGE)
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)

    async def agent(base, stop):
        async with httpx.AsyncClient(base_url=base) as http:
            await _answered(http, "/livez", 200)
            async with Client(StreamableHttpTransport(f"{base}/mcp", headers=TOKEN)) as client:
                sid = await _appium_session(client)
                press = asyncio.create_task(client.call_tool("press_keycode", {"session_id": sid, "keycode": "4"}))
                assert await asyncio.to_thread(pressing.wait, 30)
                signaled = time.monotonic()
                stop()
                draining = await _answered(http, "/readyz", 503)
                another = await client.call_tool("start_session", {
                    "driver": "appium", "url": "http://appium.test:4723", "capabilities": {"platformName": "Android"},
                    "elements_sources": ["appium_find_element"],
                }, raise_on_error=False)
                release.set()
                pressed = await press
                await client.call_tool("terminate_session", {"session_id": sid})
        return draining, another, pressed, signaled

    (draining, another, pressed, signaled), code = _serving_http(agent)

    assert draining.json() == {"status": "draining"}
    assert another.is_error
    assert "shutting down and takes no new sessions" in another.content[0].text
    assert not pressed.is_error
    assert device.commands("press_keycode") == [("press_keycode", 4)]
    # the drain ended with the last session, well before its timeout
    assert (code, time.monotonic() - signaled < timeout_s) == (None, True)


def test_an_http_mcp_server_at_its_session_limit_reports_full_and_refuses_another(monkeypatch):
    monkeypatch.setenv(server_ops.ENV_MAX_SESSIONS, "1")
    _named_caller(monkeypatch)
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer(page=PAGE).remote)

    async def agent(base, stop):
        async with httpx.AsyncClient(base_url=base) as http:
            await _answered(http, "/livez", 200)
            async with Client(StreamableHttpTransport(f"{base}/mcp", headers=TOKEN)) as client:
                sid = await _appium_session(client)
                full = await http.get("/readyz")
                another = await client.call_tool("start_session", {
                    "driver": "appium", "url": "http://appium.test:4723", "capabilities": {"platformName": "Android"},
                    "elements_sources": ["appium_find_element"],
                }, raise_on_error=False)
                await client.call_tool("terminate_session", {"session_id": sid})
                ready = await http.get("/readyz")
        stop()
        return full, another, ready

    (full, another, ready), _ = _serving_http(agent)

    assert (full.status_code, full.json(), ready.status_code) == (503, {"status": "full"}, 200)
    assert another.is_error
    assert "limit of 1 sessions" in another.content[0].text


def test_metrics_of_an_http_mcp_server_need_its_token_and_count_each_keyword_run(monkeypatch):
    pytest.importorskip("prometheus_client")
    _named_caller(monkeypatch)
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer(page=PAGE).remote)

    async def agent(base, stop):
        async with httpx.AsyncClient(base_url=base) as http:
            await _answered(http, "/livez", 200)
            refused = await http.get("/metrics")
            before = (await http.get("/metrics", headers=TOKEN)).text
            async with Client(StreamableHttpTransport(f"{base}/mcp", headers=TOKEN)) as client:
                sid = await _appium_session(client)
                text = await client.call_tool("get_text", {"session_id": sid, "element": "//*[@text='Welcome']"})
                after = (await http.get("/metrics", headers=TOKEN)).text
                await client.call_tool("terminate_session", {"session_id": sid})
        stop()
        return refused, text, _keyword_runs(after, "get_text") - _keyword_runs(before, "get_text"), after

    (refused, text, ran, shown), _ = _serving_http(agent)

    assert refused.status_code == 401
    assert "Welcome" in text.content[0].text
    assert ran == 1
    assert 'route="/mcp"' in shown


S1 = "0b6f9c1e-6a8e-4d3b-9b8e-2f4c1a7d5e90"
STEPS = f"optics://session/{S1}/steps"


class _Desktop:
    """A driver whose screen is a list of compact rows; it records each keyword it runs."""

    def __init__(self, rows):
        self.rows, self.ran, self.ended, self.gate, self.effect = rows, [], [], None, None
        self.strategy = "XPath"

    async def read(self, _png):
        return [dict(row, extra=dict(row["extra"])) for row in self.rows]

    async def run(self, keyword, params):
        self.ran.append(keyword)
        if self.gate:
            await self.gate.wait()
        if self.effect:
            self.effect()
        return None, self.strategy


def _row(text, cls, act=("tap",), area="", hint=""):
    extra = {"class": cls, **({"area": area} if area else {}), **({"hint": hint} if hint else {})}
    loc = f'//{cls}[@name="{hint or text}"]'
    return {"text": text, "act": list(act), "bounds": [0, 0, 10, 10], "loc": loc, "extra": extra}


@pytest.fixture
def desktop(monkeypatch, fake_time):
    from optics_framework.common.agent_core import AgentSession, keyword_catalog

    monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
    screen = _Desktop([_row("Calendar", "window"), _row("Add Event", "button")])

    async def end(session_id):
        screen.ended.append(session_id)
    monkeypatch.setattr(expose_api, "delete_session", end)
    keywords = keyword_catalog(mcp_server._keyword_functions(), coordinates=True)
    agent = AgentSession(screen.read, screen.run, keywords)
    monkeypatch.setitem(mcp_server._STATES, S1, mcp_server._Slot(agent, _no_screenshot, owner="client"))
    monkeypatch.setitem(expose_api.session_manager.sessions, S1, object())
    return screen


def _calls(*calls):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            return [await client.call_tool(tool, args, raise_on_error=False) for tool, args in calls]

    return _run(go())


def _shown(reply):
    """What a client that prefers structured content, as Claude Code does, puts in front of the agent."""
    if reply.structured_content is not None:
        return json.dumps(reply.structured_content)
    return "\n".join(c.text for c in reply.content if getattr(c, "text", None))


def _camera_row(text):
    return {"text": text, "act": ["tap"], "bounds": [0, 0, 10, 10], "extra": {"class": "Text"}, "ocr": True, "ocr_index": 0}


def _label_row(text):
    return {"text": text, "act": ["tap"], "bounds": [0, 0, 10, 10], "extra": {"class": "button"}}


@pytest.mark.parametrize(("row", "verified"), [
    (_camera_row, "pass"),
    (_label_row, "unknown"),
], ids=["a_camera_row_is_named_as_exactly_as_a_camera_can", "a_bare_label_on_a_screen_with_locators_is_not"])
def test_a_tap_that_ocr_found(desktop, row, verified):
    desktop.rows, desktop.strategy = [row("Pay")], "OCR"
    desktop.effect = lambda: desktop.rows.append(row("Paid"))

    reply, = _calls(("tap", {"target": "Pay", "expect_present": ["Paid"]}))

    assert f"verified: {verified}" in _shown(reply)
    assert ("not by an exact locator" in _shown(reply)) == (verified == "unknown")


def test_the_steps_of_an_ended_session_stay_readable_by_their_owner(desktop, monkeypatch):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            await client.call_tool("tap", {"target": "Add Event"})
            ended = await client.call_tool("terminate_session", {})
            steps = json.loads((await client.read_resource(STEPS))[0].text)
            monkeypatch.setattr(mcp_server, "_caller", lambda: "someone else")
            with pytest.raises(Exception, match="No session"):
                await client.read_resource(STEPS)
            return ended, steps

    ended, steps = _run(go())

    assert desktop.ended == [S1]
    assert STEPS in _shown(ended)
    assert "agent-skills/write-a-suite/SKILL.md" in _shown(ended)
    assert steps["modules_csv"].strip() in _shown(ended)
    assert [step["keyword"] for step in steps["steps"]] == ["Press Element"]
    assert "Press Element" in steps["modules_csv"]


def _steps_of(sid):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            return json.loads((await client.read_resource(f"optics://session/{sid}/steps"))[0].text)

    return _run(go())


def test_the_steps_of_a_local_session_outlive_a_server_restart(desktop, monkeypatch):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "")
    monkeypatch.setattr(mcp_server._STATES[S1], "owner", "")
    _calls(("tap", {"target": "Add Event"}))

    mcp_server._STATES.clear()
    mcp_server._ENDED.clear()
    tapped, = _calls(("tap", {"target": "Add Event", "session_id": S1}))

    assert [step["keyword"] for step in _steps_of(S1)["steps"]] == ["Press Element"]
    assert f"has ended. The MCP server stopped before it ended the session. Its 1 recorded steps are at {STEPS}" in _shown(tapped)


def _answer(text):
    return "run_keyword", {"keyword": "handle_dialogs", "params": {"answer": "accept", "text": text}}


# A marked prompt answer is kept as an element, which a later answer then names.
@pytest.mark.parametrize(("calls", "held"), [
    ([("type_text", {"target": "Password", "text": "hunter2-secret"})], "password_value"),
    ([_answer("@:hunter2-secret"), _answer("${secret_value}")], "secret_value"),
], ids=["a_typed_password", "a_marked_prompt_answer"])
def test_a_secret_reaches_the_steps_and_the_saved_file_only_as_a_variable(desktop, monkeypatch, calls, held):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "")
    monkeypatch.setattr(mcp_server._STATES[S1], "owner", "")
    desktop.rows.append(_row("", "text_field", act=("tap", "input"), hint="Password"))

    replies = _calls(*calls)
    steps = _steps_of(S1)
    saved = (pathlib.Path(os.environ["OPTICS_HOME"]) / "mcp" / "steps" / f"{S1}.json").read_text()

    assert "${" + held + "}" in steps["modules_csv"]
    assert "<redacted>" not in steps["modules_csv"]
    assert f"{held},<redacted>" in steps["elements_csv"]
    assert any("<redacted>" in note and "ENV:" in note for note in steps["notes"])
    assert "hunter2-secret" not in json.dumps(steps) + saved
    assert not any(reply.is_error for reply in replies)


def _trajectory_of(sid):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            return json.loads((await client.read_resource(f"optics://session/{sid}/trajectory"))[0].text)

    return _run(go())


def test_the_trajectory_holds_every_step_and_its_heals_and_outlives_the_session(desktop):
    def heals():
        trajectory.report_heal(trajectory.heal_document("press_element Add Event", True, "Healed.", [], 1.0))

    def not_found():
        raise OpticsError(Code.E0201, message="Element not found: Add Event")

    def gone():
        raise OpticsError(Code.E0106, message="The browser closed")

    desktop.effect = heals
    _calls(("tap", {"target": "Add Event"}))
    desktop.effect = not_found
    _calls(("tap", {"target": "Add Event"}))
    desktop.effect = gone
    _calls(("tap", {"target": "Add Event"}))
    document = _trajectory_of(S1)
    healed, failed, lost = (step["observation"]["results"][0] for step in document["steps"])

    assert document["agent"]["extra"] == {"surface": "mcp"}
    assert healed["content"].startswith("ok")
    assert 'button "Add Event"' in healed["content"]
    assert healed["subagent_trajectory_ref"] == [{"trajectory_id": document["subagent_trajectories"][0]["trajectory_id"]}]
    assert failed["content"].startswith("FAIL")
    assert "E0201" in failed["content"]
    assert lost["content"].startswith("FAIL")
    assert "E0106" in lost["content"]


def test_a_session_that_ran_no_steps_has_no_trajectory_to_read(desktop):
    with pytest.raises(Exception, match="has run no steps"):
        _trajectory_of(S1)


def test_a_session_ended_before_a_restart_names_what_was_kept(desktop, monkeypatch):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "")
    monkeypatch.setattr(mcp_server._STATES[S1], "owner", "")
    _calls(("tap", {"target": "Add Event"}))
    mcp_server._STATES.clear()
    mcp_server._ENDED.clear()

    with pytest.raises(Exception, match="only its steps were kept"):
        _trajectory_of(S1)


def test_a_short_marked_prompt_answer_is_masked_on_every_screen_of_the_trajectory(desktop):
    desktop.effect = lambda: desktop.rows.append(_row("Answered 7k2", "label"))

    replies = _calls(_answer("@:7k2"), ("tap", {"target": "Add Event"}))
    document = json.dumps(_trajectory_of(S1))

    assert "Answered" in document
    assert "7k2" not in document
    assert not any(reply.is_error for reply in replies)


@pytest.mark.parametrize(("variable", "listed"), [(None, True), ("OPTICS_NO_FEEDBACK", False), ("DO_NOT_TRACK", False)])
def test_send_feedback_is_a_core_tool_unless_the_user_opts_out(monkeypatch, variable, listed):
    for opt_out in ("OPTICS_NO_FEEDBACK", "DO_NOT_TRACK"):
        monkeypatch.delenv(opt_out, raising=False)
    if variable:
        monkeypatch.setenv(variable, "1")

    async def names():
        async with Client(mcp_server.build_server()) as client:
            return {tool.name for tool in await client.list_tools()}
    assert ("send_feedback" in asyncio.run(names())) is listed


def test_send_feedback_posts_a_scrubbed_report_and_never_asks_for_a_retry(monkeypatch):
    posted = []

    def post(url, json, **_):
        posted.append((url, json))
        return SimpleNamespace(status_code=429)
    monkeypatch.setattr(feedback.requests, "post", post)

    async def send():
        async with Client(mcp_server.build_server()) as client:
            return await client.call_tool("send_feedback", {
                "kind": "broken", "impact": "blocked", "task": "sign in",
                "description": "tap did nothing; mail me at dev@example.com",
            })
    reply = asyncio.run(send())
    (url, body), = posted
    assert url == "https://optics-framework.org/api/feedback"
    assert body["description"] == "tap did nothing; mail me at [email]"
    assert body["transport"] == "stdio"
    assert "Carry on with your task" in reply.content[0].text


async def test_mcp_store_as_cannot_overwrite_caller_supplied_elements(monkeypatch):
    from optics_framework.common.models import ElementData

    class _FakeDriver:
        def supports(self, _method: str) -> bool:
            return True

    fake_session = SimpleNamespace(
        session_id=S1,
        device="",
        group=None,
        keyword_lock=asyncio.Lock(),
        on_device=lambda fn, *a: fn(*a),
        driver=SimpleNamespace(instances=[_FakeDriver()]),
        elements=ElementData(elements={"login_button": ["id:login"], "password": ["secret"]}),
        optics=SimpleNamespace(
            build=lambda _cls: SimpleNamespace(
                strategy_manager=SimpleNamespace(capture_screenshot_bytes=lambda: b""),
            )
        ),
    )

    monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
    monkeypatch.setattr(expose_api.session_manager, "sessions", {S1: fake_session})
    monkeypatch.setattr(mcp_server, "read_screen", lambda _obs, _png=None: [])

    async def fake_execute(_sid, request):
        return expose_api.ExecutionResponse(execution_id="e1", status="SUCCESS", data={"result": "val"})

    monkeypatch.setattr(expose_api, "execute_keyword", fake_execute)

    slot = await mcp_server._new_slot(S1)
    monkeypatch.setitem(mcp_server._STATES, S1, slot)

    async with Client(mcp_server.build_server("core")) as core:
        blocked = await core.call_tool(
            "run_keyword",
            {"keyword": "get_text", "params": {"element": "id:x", "store_as": "login_button"}, "session_id": S1},
            raise_on_error=False,
        )
        blocked_var = await core.call_tool(
            "run_keyword",
            {"keyword": "get_text", "params": {"element": "id:x", "store_as": "${password}"}, "session_id": S1},
            raise_on_error=False,
        )
        allowed = await core.call_tool(
            "run_keyword",
            {"keyword": "get_text", "params": {"element": "id:x", "store_as": "fresh_var"}, "session_id": S1},
            raise_on_error=False,
        )

    assert blocked.is_error
    assert "cannot overwrite the caller element" in _shown(blocked)
    assert blocked_var.is_error
    assert "cannot overwrite the caller element" in _shown(blocked_var)
    assert not allowed.is_error


async def test_mcp_start_session_keeps_every_device_session_header_when_screens_are_large(monkeypatch):
    from optics_framework.common.models import ElementData

    s1, s2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    group = SimpleNamespace(session_id="group-1")

    class _FakeDriver:
        def supports(self, _method: str) -> bool:
            return True

        def session_notes(self) -> list[str]:
            return []

    def _fake_session(sid: str, device: str):
        return SimpleNamespace(
            session_id=sid,
            device=device,
            group=group,
            keyword_lock=asyncio.Lock(),
            on_device=lambda fn, *a: fn(*a),
            driver=SimpleNamespace(instances=[_FakeDriver()]),
            elements=ElementData(),
            optics=SimpleNamespace(
                build=lambda _cls: SimpleNamespace(
                    strategy_manager=SimpleNamespace(capture_screenshot_bytes=lambda: b""),
                ),
                get_element_source=lambda: SimpleNamespace(instances=[object()]),
                get_text_detection=lambda: SimpleNamespace(instances=[object()]),
            ),
        )

    sessions = {s1: _fake_session(s1, "PH1"), s2: _fake_session(s2, "PH2")}
    big_rows = [_row(f"Row {i} " + ("x" * 200), "button") for i in range(80)]

    monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
    monkeypatch.setattr(expose_api.session_manager, "sessions", sessions)
    monkeypatch.setattr(mcp_server, "read_screen", lambda _obs, _png=None: big_rows)

    async def fake_start(_config, _idle_s):
        return expose_api.SessionResponse(
            session_id="group-1",
            status="created",
            driver_type="playwright",
            devices={
                "PH1": expose_api.StartedDevice(session_id=s1, driver_type="playwright"),
                "PH2": expose_api.StartedDevice(session_id=s2, driver_type="playwright"),
            },
        )

    monkeypatch.setattr(expose_api, "start_session", fake_start)

    try:
        async with Client(mcp_server.build_server("core")) as client:
            reply = await client.call_tool(
                "start_session",
                {
                    "devices": {
                        "PH1": {"driver": "playwright"},
                        "PH2": {"driver": "playwright"},
                    }
                },
            )
    finally:
        for sid in (s1, s2):
            mcp_server._STATES.pop(sid, None)

    text = _shown(reply)
    assert f"session {s1} (PH1, playwright)" in text
    assert f"session {s2} (PH2, playwright)" in text
    assert "more lines cut" in text


def test_stdio_mcp_check_locators_drives_chrome_vary_screen_while_remote_serve_refuses_chrome(monkeypatch):
    from optics_framework.common.elementsource_interface import ElementSourceInterface
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.models import ElementData
    from optics_framework.common.strategies import StrategyManager
    from optics_framework.engines.drivers.chrome import Chrome

    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    with TestClient(expose_api.app) as http_client:
        refused = http_client.post("/v1/sessions/start", json={"driver_sources": ["chrome"]})
    assert refused.status_code == 400
    assert refused.json()["detail"]["code"] == "E0501"
    assert "chrome" in refused.json()["detail"]["message"]

    driver = Chrome({"capabilities": {"auto_setup": False, "auto_launch": False, "settle_timeout_ms": 0}})
    varied: list[tuple[str, object]] = []
    monkeypatch.setattr(driver, "execute_script", lambda script, *a, **kw: (0, 120) if "scrollTo" not in script and "scrollY" in script else varied.append(("script", script)))

    row_button = {
        "text": "Pay now", "act": ["tap"], "bounds": [10, 10, 110, 50],
        "extra": {"tag": "button", "id": "pay-btn"}, "loc": 'css=#pay-btn',
    }

    class _FakeSource(ElementSourceInterface):
        def capture(self): return None
        def assert_elements(self, elements, timeout=30, rule="any", polling_interval=0.5): pass
        def locate(self, element, index=0):
            return element if element in ("css=#pay-btn", "Pay now", "id:pay-btn") else None
        def get_bbox_for_element(self, element):
            return ((10, 10), (110, 50)) if element else None
        def count(self, element):
            return 1 if element in ("css=#pay-btn", "Pay now", "id:pay-btn") else 0
        def get_interactive_elements(self, filter_config=None):
            return [row_button]
        def get_page_source(self): return ("", "")

    _FakeSource.__abstractmethods__ = frozenset()
    src = _FakeSource()
    src.driver = driver
    manager = StrategyManager(InstanceFallback([src]), None, None)

    class _FakeSession:
        session_id = "chrome-local"
        device = ""
        devices: dict = {}
        keyword_lock = asyncio.Lock()
        elements = ElementData()

        def __init__(self):
            self.group = self
            self.driver = driver
            self.optics = SimpleNamespace(build=lambda _cls: SimpleNamespace(strategy_manager=manager, element_source=InstanceFallback([src])))

        def on_device(self, fn, *args, **kwargs):
            return fn(*args, **kwargs)

    fake_session = _FakeSession()
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setattr(mcp_server, "_caller", lambda: "stdio-user")
    monkeypatch.setitem(expose_api.session_manager.sessions, "chrome-local", fake_session)
    from optics_framework.common.agent_core import AgentSession

    async def read_rows(_png=None):
        return [row_button]

    async def run_kw(_kw, _params):
        return None, None

    agent = AgentSession(read_rows, run_kw, {})
    monkeypatch.setitem(mcp_server._STATES, "chrome-local", mcp_server._Slot(agent, _no_screenshot, owner="stdio-user"))

    try:
        async def go():
            async with Client(mcp_server.build_server("core")) as mcp_client:
                tools = {t.name: t.annotations for t in await mcp_client.list_tools()}
                await mcp_client.call_tool("observe", {"session_id": "chrome-local"})
                before_clear = mcp_server._STATES["chrome-local"].session.refs.latest
                by_ref = await mcp_client.call_tool(
                    "check_locators",
                    {"ref": "e1", "looks": ["reread", "scroll"], "session_id": "chrome-local"},
                )
                after_check = mcp_server._STATES["chrome-local"].session.refs.latest
                by_explicit = await mcp_client.call_tool(
                    "check_locators",
                    {"locator": "css=#pay-btn", "looks": [], "session_id": "chrome-local"},
                )
                return tools["check_locators"], before_clear, by_ref, after_check, by_explicit

        hints, before_clear, by_ref, after_check, by_explicit = _run(go())
    finally:
        mcp_server._STATES.pop("chrome-local", None)
        expose_api.session_manager.sessions.pop("chrome-local", None)

    assert not hints.read_only_hint
    assert before_clear is not None
    assert after_check is None
    assert not by_ref.is_error
    payload = json.loads(_shown(by_ref))
    assert [look["name"] for look in payload["looks"]] == ["now", "reread 1", "scroll"]
    assert any("scrollTo" in str(item) for item in varied)
    assert payload["candidates"]
    assert payload["candidates"][payload["order"][0]]["survived"] == len(payload["looks"])
    explicit_payload = json.loads(_shown(by_explicit))
    assert [look["name"] for look in explicit_payload["looks"]] == ["now"]
    assert any(c["locator"] == "css=#pay-btn" for c in explicit_payload["candidates"])
