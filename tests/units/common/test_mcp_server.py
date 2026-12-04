import asyncio
import base64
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
from fastmcp.exceptions import ToolError

from optics_framework.common import expose_api, http_guard, server_ops
from optics_framework.common.agent_core import RESOURCE_KEYWORDS
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import (
    internal_logger,
    logging_manager,
)
from optics_framework.helper import feedback, mcp_server
from tests.units.fake_appium import AppiumServer


async def _no_screenshot():
    raise AssertionError("the test screen has no screenshot")


@pytest.fixture
def owned(monkeypatch):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "client")

    def own(*sids: str) -> None:
        for sid in sids:
            agent = SimpleNamespace(expand_refs=lambda keyword, params: params, refs=SimpleNamespace(latest=None))
            slot = mcp_server._Slot(agent, _no_screenshot, owner="client")
            monkeypatch.setitem(mcp_server._STATES, sid, slot)

    return own


def _run(coro):
    return asyncio.run(coro)


def test_readonly_observers_excluded_from_tools():
    server = mcp_server.build_server("full")
    names = {t.name for t in _run(server._list_tools())}
    for observer in RESOURCE_KEYWORDS:
        assert observer not in names


def test_http_error_translates_to_tool_error(owned):
    owned("missing")
    server = mcp_server.build_server("full")

    async def go():
        async with Client(server) as client:
            await client.call_tool("press_element", {"session_id": "missing", "element": "X"})

    call = go()
    with pytest.raises(ToolError, match="Session not found"):
        _run(call)


def test_decode_screenshot_handles_data_url():
    raw = b"abc"
    data_url = "data:image/png;base64," + base64.b64encode(raw).decode()
    assert mcp_server._decode_screenshot(data_url) == raw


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


@pytest.mark.parametrize(("token", "authorization", "path", "status"), [
    ("", None, "/mcp", 200),
    ("s3cret", None, "/mcp", 401),
    ("s3cret", "Bearer wrong", "/mcp", 401),
    ("s3cret", "Bearer s3cret", "/mcp", 200),
    # Probe paths stay open without the token; MCP served at one of them, or at the REST server's, must not.
    ("s3cret", None, "/", 401),
    ("s3cret", None, "/health", 401),
    ("s3cret", None, "/livez", 401),
], ids=["no token set", "no credential", "wrong token", "right token", "no credential at /", "no credential at /health",
        "no credential at a probe path"])
def test_a_set_api_token_guards_the_http_transport(monkeypatch, token, authorization, path, status):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setattr(fastmcp.settings, "streamable_http_path", path)
    headers = _MCP_ACCEPT | ({"Authorization": authorization} if authorization else {})
    with _served_http_app(monkeypatch) as client:
        assert client.post(path, json=_INITIALIZE, headers=headers).status_code == status


@pytest.mark.parametrize(("authorization", "path", "status"), [
    ("Bearer tok-alice-1", "/mcp", 200),
    ("Bearer wrong", "/mcp", 401),
    (None, "/", 401),
    (None, "/health", 401),
], ids=["a caller's token", "wrong token", "no credential at /", "no credential at /health"])
def test_named_caller_tokens_guard_the_http_transport(monkeypatch, authorization, path, status):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1,bob:tok-bob-2")
    monkeypatch.setattr(fastmcp.settings, "streamable_http_path", path)
    headers = _MCP_ACCEPT | ({"Authorization": authorization} if authorization else {})
    with _served_http_app(monkeypatch) as client:
        assert client.post(path, json=_INITIALIZE, headers=headers).status_code == status


def test_a_malformed_token_list_stops_the_http_transport_at_start(monkeypatch):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:")
    with pytest.raises(OpticsError) as err:
        _served_http_app(monkeypatch)
    assert err.value.code == Code.E0501


@pytest.mark.parametrize(("origin", "allowed", "exposed"), [
    ("https://tester.example", "https://tester.example", "mcp-session-id"),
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
    ("mcp.example.com", "mcp.example.com:8090", 200),
    ("*.example.com", "mcp.example.com:8090", 200),
    ("*.example.com", "example.org", 421),
], ids=["exact_host", "wildcard_host", "other_host"])
def test_the_http_transport_answers_the_allowed_host_patterns(monkeypatch, allowed, host, status):
    monkeypatch.setenv(http_guard.ENV_ALLOWED_HOSTS, allowed)
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    with _served_http_app(monkeypatch) as client:
        assert client.post("/mcp", json=_INITIALIZE, headers=_MCP_ACCEPT | {"Host": host}).status_code == status


@pytest.mark.parametrize(("token", "callers", "host", "warned"), [
    ("", "", "127.0.0.1", None),
    ("", "", "0.0.0.0", "with no authentication"),  # nosec B104 - a bind address under test, not a listener
    ("s3cret", "", "0.0.0.0", "the API token travels in clear text"),  # nosec B104
    ("", "alice:tok-alice-1", "0.0.0.0", "the API token travels in clear text"),  # nosec B104
], ids=["loopback", "exposed_without_token", "exposed_with_token", "exposed_with_named_tokens"])
def test_a_server_bound_beyond_loopback_says_what_it_exposes(monkeypatch, internal_log, token, callers, host, warned):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, token)
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, callers)
    _served_http_app(monkeypatch, host)
    exposure = [text for _, text in internal_log if "listens on" in text]
    assert len(exposure) == (1 if warned else 0)
    assert all(warned in text for text in exposure)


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


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _serving_http(agent):
    """Serve ``optics mcp --transport http`` on this thread while ``agent(base_url, stop)`` drives it from another.

    Only the serving thread takes signals, so the agent calls ``stop`` to send the server SIGTERM. Returns what the
    agent returned and the code the server exited with (None when it returned).
    """
    port, outcome, stopped = _free_port(), {}, threading.Event()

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
    pressing, release = threading.Event(), threading.Event()
    device = AppiumServer({"press_keycode": lambda *_: (pressing.set(), release.wait(30))}, page=PAGE)
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)

    async def agent(base, stop):
        async with httpx.AsyncClient(base_url=base) as http:
            await _answered(http, "/livez", 200)
            async with Client(f"{base}/mcp") as client:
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


def test_metrics_of_an_http_mcp_server_need_its_token_and_count_each_keyword_run(monkeypatch):
    pytest.importorskip("prometheus_client")
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")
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


def test_the_app_argument_names_the_app_of_a_desktop_session():
    assert mcp_server._session_caps("appium", "B", {"platformName": "Mac"})["app"] == "B"


@pytest.mark.parametrize(("args", "shown"), [
    ({"driver": "xa11y", "app": "Notes"}, "platformName"),
    ({"driver": "appium", "url": "http://127.0.0.1:9", "capabilities": {"platformName": "Android"}},
     "agent-skills/set-up-android/SKILL.md"),
    ({"driver": "playwright", "app": "about:blank", "url": "ws://127.0.0.1:9", "capabilities": {"protocol": "pigeon"}},
     "optics-framework.org/docs/reference/config.md"),
], ids=[
    "unknown_driver_names_the_desktop_form", "no_appium_server_links_the_setup_steps",
    "bad_setting_links_the_config_reference",
])
def test_a_session_that_cannot_start_says_what_to_do(args, shown):
    async def go():
        async with Client(mcp_server.build_server("full")) as client:
            return await client.call_tool("start_session", args, raise_on_error=False)

    reply = _run(go())
    assert reply.is_error
    assert shown in reply.content[0].text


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


@pytest.mark.parametrize(("call", "shown"), [
    (("tap", {"target": "Add Event"}), "expect_present"),
    (("observe", {"query": "Save"}), 'no row of 2 holds "Save"'),
    (("tap", {"target": "@332,952"}), '"@332,952" is a position, not a target; pass a ref'),
], ids=["unchanged_action_asks_for_an_expectation", "empty_query_counts_rows", "position_target_names_what_works"])
def test_what_the_agent_sees_says_what_to_do_next(desktop, call, shown):
    reply, = _calls(call)
    assert shown in _shown(reply)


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


def test_a_check_names_each_unmet_expectation_and_shows_the_screen(desktop):
    checked, = _calls(("check", {"present": ["Calendar"], "absent": ["Add Event"], "timeout_s": 0}))

    assert 'present "Calendar": met' in _shown(checked)
    assert 'absent "Add Event": not met' in _shown(checked)
    assert 'button "Add Event"' in _shown(checked)


def test_batch_presses_a_key_by_the_name_press_key_takes(desktop):
    ran, = _calls(("batch", {"steps": [{"tool": "tap", "target": "Add Event"}, {"tool": "press_key", "key": "Escape"}]}))

    assert not ran.is_error, _shown(ran)
    assert desktop.ran == ["press_element", "press_keycode"]


def test_rows_with_a_screenshot_give_each_box_in_the_image(desktop, monkeypatch):
    import cv2
    import numpy as np

    png = cv2.imencode(".png", np.zeros((40, 60, 3), dtype=np.uint8))[1].tobytes()
    async def shot():
        return png
    monkeypatch.setattr(mcp_server._STATES[S1], "shot", shot)

    seen, = _calls(("observe", {"screenshot": True}))

    assert 'button "Add Event" [tap] @0,0,10,10' in _shown(seen)
    assert any(c.type == "image" for c in seen.content)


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


def test_a_typed_password_reaches_the_steps_and_the_saved_file_only_as_a_variable(desktop, monkeypatch):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "")
    monkeypatch.setattr(mcp_server._STATES[S1], "owner", "")
    desktop.rows.append(_row("", "text_field", act=("tap", "input"), hint="Password"))

    _calls(("type_text", {"target": "Password", "text": "hunter2-secret"}))
    steps = _steps_of(S1)
    saved = (pathlib.Path(os.environ["OPTICS_HOME"]) / "mcp" / "steps" / f"{S1}.json").read_text()

    assert "${password_value}" in steps["modules_csv"]
    assert "<redacted>" not in steps["modules_csv"]
    assert "password_value,<redacted>" in steps["elements_csv"]
    assert any("<redacted>" in note and "ENV:" in note for note in steps["notes"])
    assert "hunter2-secret" not in json.dumps(steps) + saved


def test_a_reply_that_nests_a_long_screen_keeps_the_rows_that_fit():
    screen = "\n".join(f'button "Song number {n} {"x" * 90}" [tap]' for n in range(100))

    reply = mcp_server._reply(["session s1 (xa11y)", screen])

    assert 'button "Song number 0 ' in _shown(reply)
    assert "more lines cut" in _shown(reply)


def test_a_call_without_a_session_id_after_the_end_names_the_ended_session(desktop):
    _, tapped = _calls(("terminate_session", {}), ("tap", {"target": "Add Event"}))

    assert f"Session '{S1}' has ended. It was ended by terminate_session." in _shown(tapped)
    assert STEPS in _shown(tapped)


def test_a_failed_save_keeps_the_reply_and_leaves_no_temp_file(desktop, monkeypatch):
    monkeypatch.setattr(mcp_server, "_caller", lambda: "")
    monkeypatch.setattr(mcp_server._STATES[S1], "owner", "")
    def disk_full(*_paths):
        raise OSError("disk full")
    monkeypatch.setattr(mcp_server.os, "replace", disk_full)

    tapped, = _calls(("tap", {"target": "Add Event"}))

    assert _shown(tapped).startswith('tap e2 "Add Event" -> ok')
    assert not list((pathlib.Path(os.environ["OPTICS_HOME"]) / "mcp" / "steps").glob("*"))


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


@pytest.mark.parametrize(("extra", "expected"), [({}, True), ({"ocr_while_waiting": False}, False)], ids=["omitted", "off"])
def test_start_session_passes_the_ocr_while_waiting_setting(monkeypatch, extra, expected):
    started = []

    async def start(driver, app, config, setup=()):
        started.append(config)
        return "started"

    monkeypatch.setattr(mcp_server, "_start", start)

    async def go():
        async with Client(mcp_server.build_server("full")) as client:
            return await client.call_tool("start_session", {"driver": "playwright", "app": "about:blank", **extra})

    _run(go())
    assert started[0].ocr_while_waiting is expected
