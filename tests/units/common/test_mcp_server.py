import asyncio
import base64
import contextlib
import json
import logging
import os
import pathlib
import threading
from types import SimpleNamespace

import pytest
import uvicorn

pytest.importorskip("fastmcp")

from fastapi import HTTPException
from fastapi.testclient import TestClient
import fastmcp
from fastmcp import Client
from fastmcp.exceptions import ToolError

from optics_framework.common import expose_api, http_guard
from optics_framework.common.agent_core import RESOURCE_KEYWORDS
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import (
    internal_logger,
    use_secrets,
    logging_manager,
)
from optics_framework.helper import feedback, mcp_server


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
    # The REST server leaves its probe paths open; MCP served at one of them must not inherit that.
    ("s3cret", None, "/", 401),
    ("s3cret", None, "/health", 401),
], ids=["no token set", "no credential", "wrong token", "right token", "no credential at /", "no credential at /health"])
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


class _Keyword:
    """execute_keyword for a full-toolset session: each call is logged, and one held call waits for release()."""

    def __init__(self, monkeypatch):
        self.ran, self.terminated, self.outcome, self.secrets = [], [], "done", set()
        self.held = self.release = None
        monkeypatch.setattr(expose_api, "execute_keyword", self.execute)
        monkeypatch.setattr(expose_api.session_manager, "terminate_session", self.terminated.append)
        monkeypatch.setenv(mcp_server.ENV_CALL_TIMEOUT_S, "0.05")

    def hold(self):
        self.held, self.release = asyncio.Event(), asyncio.Event()

    async def execute(self, session_id, request):
        self.ran.append(request.keyword)
        use_secrets(self.secrets)  # as execute_keyword does with the session's element secrets
        if self.release is not None:
            self.held.set()
            await self.release.wait()
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return expose_api.ExecutionResponse(execution_id="x", status="SUCCESS", data={expose_api.KEY_RESULT: self.outcome})


@pytest.fixture
def keyword(desktop, monkeypatch):
    monkeypatch.setattr(mcp_server, "_ENDED", {})
    return _Keyword(monkeypatch)


def _http_error(code, message):
    error = OpticsError(code, message=message)
    return HTTPException(status_code=error.status_code, detail=error.to_payload(include_status=True))


def _answer(client, tool, **args):
    """A full-toolset call that must answer at once or at the 0.05 s ceiling; one that hangs fails the test."""
    return asyncio.wait_for(client.call_tool(tool, {"session_id": S1, **args}), 5)


def _scenario(go):
    """Run a whole call scenario under a deadline, so a call or a wait that never settles fails the test, not hangs it."""
    return _run(asyncio.wait_for(go(), 10))


def _full(*calls):
    async def go():
        async with Client(mcp_server.build_server("full")) as client:
            return [await _answer(client, tool, **args) for tool, args in calls]

    return _scenario(go)


def test_a_keyword_tool_returns_the_keyword_result_and_drops_the_refs_it_may_have_moved(keyword):
    slot = mcp_server._STATES[S1]
    slot.session.refs.latest = object()

    pressed, = _full(("press_element", {"element": "Add Event"}))

    assert keyword.ran == ["press_element"]
    assert _shown(pressed) == "done"
    assert slot.session.refs.latest is None
    assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)


def test_a_keyword_failure_raises_its_code_and_keeps_the_session_usable(keyword, debug_log):
    keyword.outcome = _http_error(Code.E0201, "Cannot find 'Save'")

    with pytest.raises(ToolError, match=r"^\[E0201\] Cannot find 'Save'"):
        _full(("press_element", {"element": "Save"}))

    assert [text for _, text in debug_log if "failed later" in text] == []  # its caller heard it
    slot = mcp_server._STATES[S1]
    assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)
    keyword.outcome = "done"
    assert _shown(_full(("press_element", {"element": "Add Event"}))[0]) == "done"


def test_a_timeout_raised_inside_a_keyword_is_not_taken_for_the_call_ceiling(keyword, debug_log):
    keyword.outcome = TimeoutError("The driver did not answer")

    with pytest.raises(ToolError) as raised:
        _full(("press_element", {"element": "Add Event"}))

    assert "Did not finish" not in str(raised.value)
    assert "The driver did not answer" in str(raised.value)
    slot = mcp_server._STATES[S1]
    assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)
    assert [text for _, text in debug_log if "failed later" in text] == []


def test_a_keyword_tool_that_outlasts_the_call_ceiling_times_out_and_the_session_recovers(keyword):
    slot = mcp_server._STATES[S1]

    async def go():
        keyword.hold()
        async with Client(mcp_server.build_server("full")) as client:
            with pytest.raises(ToolError, match=r"Did not finish in 0\.05 s"):
                await _answer(client, "press_element", element="Add Event")
            assert keyword.held.is_set()
            assert (slot.busy, slot.running) == (True, 1)
            with pytest.raises(ToolError, match=f"Session {S1} is busy"):
                await _answer(client, "press_element", element="Add Event")
            keyword.release.set()
            while slot.running:
                await asyncio.sleep(0)
            assert (slot.busy, slot.lock.locked()) == (False, False)
            keyword.release = None
            return await _answer(client, "enter_text", element="Title", text="Lunch")

    entered = _scenario(go)

    assert keyword.ran == ["press_element", "enter_text"]
    assert _shown(entered) == "done"


def test_a_keyword_tool_on_a_busy_session_says_busy_without_running_the_keyword(keyword):
    slot = mcp_server._STATES[S1]
    slot.busy, slot.running = True, 1

    with pytest.raises(ToolError, match=f"Session {S1} is busy"):
        _full(("press_element", {"element": "Add Event"}))

    assert keyword.ran == []


def test_a_keyword_tool_that_loses_the_driver_closes_only_that_session_and_keeps_its_steps(keyword, monkeypatch):
    other = mcp_server._Slot(SimpleNamespace(), _no_screenshot, owner="client")
    monkeypatch.setitem(mcp_server._STATES, "other", other)
    keyword.outcome = _http_error(Code.E0101, "The driver session is gone")

    with pytest.raises(ToolError, match=r"^\[E0101\] The driver session is gone"):
        _full(("press_element", {"element": "Add Event"}))

    assert S1 not in mcp_server._STATES
    assert keyword.terminated == [S1]
    assert mcp_server._STATES["other"] is other
    assert mcp_server._ENDED[S1].why == "Its driver session ended."
    with pytest.raises(ToolError, match=f"Session '{S1}' has ended. Its driver session ended. Its 0 recorded steps"):
        _full(("press_element", {"element": "Add Event"}))
    assert keyword.ran == ["press_element"]


@pytest.fixture
def debug_log(internal_log):
    level = internal_logger.level
    internal_logger.setLevel(logging.DEBUG)
    yield internal_log
    internal_logger.setLevel(level)


def _watch_leaving(monkeypatch):
    """How each call under ``_within_ceiling`` ended for its caller, by exception name: ``Fail`` past the ceiling,
    ``CancelledError`` when the caller cancelled."""
    within_ceiling, gone = mcp_server._within_ceiling, []

    async def watched(slot, locked):
        try:
            return await within_ceiling(slot, locked)
        except BaseException as exc:
            gone.append(type(exc).__name__)
            raise

    monkeypatch.setattr(mcp_server, "_within_ceiling", watched)
    return gone


@pytest.mark.parametrize("left_by", ["timeout", "cancel"])
def test_a_keyword_call_its_caller_left_keeps_the_session_busy_until_it_ends_and_logs_its_late_failure_masked(
    keyword, monkeypatch, debug_log, left_by,
):
    slot = mcp_server._STATES[S1]
    keyword.secrets = {"hunter2-secret"}
    keyword.outcome = _http_error(Code.E0201, "Cannot find hunter2-secret")
    if left_by == "cancel":
        monkeypatch.setenv(mcp_server.ENV_CALL_TIMEOUT_S, "60")
    gone = _watch_leaving(monkeypatch)

    async def go():
        keyword.hold()
        async with Client(mcp_server.build_server("full")) as client:
            call = asyncio.ensure_future(client.call_tool("press_element", {"session_id": S1, "element": "Add Event"}))
            await keyword.held.wait()
            if left_by == "cancel":
                call.cancel()
            while not gone:
                await asyncio.sleep(0)
            assert (slot.lock.locked(), slot.running, slot.busy) == (True, 1, True)
            with pytest.raises(ToolError, match=f"Session {S1} is busy"):
                await _answer(client, "go_back")
            assert keyword.ran == ["press_element"]
            keyword.release.set()
            while slot.running:
                await asyncio.sleep(0)
            keyword.release, keyword.outcome = None, "done"
            with contextlib.suppress(ToolError, asyncio.CancelledError):
                await call
            return await _answer(client, "go_back")

    after = _scenario(go)

    assert gone[0] == {"timeout": "Fail", "cancel": "CancelledError"}[left_by]
    assert keyword.ran == ["press_element", "go_back"]
    assert _shown(after) == "done"
    assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)
    late = [text for _, text in debug_log if "failed later" in text]
    assert late == ["A call its caller stopped waiting for failed later: [E0201] Cannot find ****"]


def test_a_core_action_past_the_call_ceiling_replies_timeout_and_keeps_the_session_busy_until_it_ends(
    desktop, monkeypatch,
):
    monkeypatch.setenv(mcp_server.ENV_CALL_TIMEOUT_S, "0.05")
    slot = mcp_server._STATES[S1]

    async def go():
        desktop.gate = asyncio.Event()
        async with Client(mcp_server.build_server("core")) as client:
            late = await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)
            held = (slot.busy, slot.running, slot.lock.locked())
            busy = await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)
            desktop.gate.set()
            while slot.running:
                await asyncio.sleep(0)
            settled = (slot.busy, slot.running, slot.lock.locked())
            return late, held, busy, settled, await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)

    late, held, busy, settled, again = _scenario(go)

    assert late.is_error
    assert _shown(late).startswith("Did not finish in 0.05 s.\nNext: The device may still be busy")
    assert held == (True, 1, True)
    assert busy.is_error
    assert _shown(busy).startswith(f"Session {S1} is busy.\nNext: The previous action is still running")
    assert settled == (False, 0, False)
    assert not again.is_error
    assert len(desktop.ran) == 2


def test_a_core_action_its_caller_cancelled_keeps_the_session_busy_until_it_ends(desktop, monkeypatch):
    monkeypatch.setenv(mcp_server.ENV_CALL_TIMEOUT_S, "60")
    slot = mcp_server._STATES[S1]
    gone = _watch_leaving(monkeypatch)

    async def go():
        desktop.gate = asyncio.Event()
        async with Client(mcp_server.build_server("core")) as client:
            call = asyncio.ensure_future(client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False))
            while not desktop.ran:
                await asyncio.sleep(0)
            call.cancel()
            while not gone:
                await asyncio.sleep(0)
            held = (slot.busy, slot.running, slot.lock.locked())
            busy = await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)
            desktop.gate.set()
            while slot.running:
                await asyncio.sleep(0)
            settled = (slot.busy, slot.running, slot.lock.locked())
            with contextlib.suppress(asyncio.CancelledError):
                await call
            return held, busy, settled, await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)

    held, busy, settled, again = _scenario(go)

    assert gone == ["CancelledError"]
    assert held == (True, 1, True)
    assert busy.is_error
    assert _shown(busy).startswith(f"Session {S1} is busy.")
    assert settled == (False, 0, False)
    assert not again.is_error
    assert len(desktop.ran) == 2


def test_a_cancel_that_reaches_a_call_after_it_ended_leaves_the_session_free(desktop):
    slot = mcp_server._STATES[S1]
    seen = []

    async def go():
        gate, inner = asyncio.Event(), []

        async def locked():
            inner.append(asyncio.current_task())
            await gate.wait()
            return "done"

        outer = asyncio.ensure_future(mcp_server._within_ceiling(slot, locked))
        while not inner:
            await asyncio.sleep(0)

        def cancel_once_settled(_):
            seen.append((slot.running, slot.busy))
            outer.cancel()

        inner[0].add_done_callback(cancel_once_settled)  # after settle and after the wait has seen the call end
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await outer

    _scenario(go)

    assert seen == [(0, False)]
    assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)


def test_a_core_action_that_loses_the_driver_ends_the_session(desktop, monkeypatch):
    terminated = []
    monkeypatch.setattr(expose_api.session_manager, "terminate_session", terminated.append)
    monkeypatch.setattr(mcp_server, "_ENDED", {})

    def lost():
        raise OpticsError(Code.E0101, message="The driver session is gone")

    desktop.effect = lost

    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            return await client.call_tool("tap", {"target": "Add Event"}, raise_on_error=False)

    reply = _scenario(go)

    assert reply.is_error
    assert "[E0101]" in _shown(reply)
    assert S1 not in mcp_server._STATES
    assert terminated == [S1]


class _Dispatch:
    """execute_keyword for full-toolset compatibility checks: records each call's session, keyword and params; a
    session named in ``hold`` waits for ``release`` before it answers."""

    def __init__(self, monkeypatch, outcome="done"):
        self.calls, self.outcome, self.hold, self.release, self.finished = [], outcome, set(), asyncio.Event(), []
        monkeypatch.setattr(expose_api, "execute_keyword", self.execute)

    async def execute(self, session_id, request):
        self.calls.append((session_id, request.keyword, dict(request.params)))
        if session_id in self.hold:
            await self.release.wait()
        self.finished.append(session_id)
        return expose_api.ExecutionResponse(execution_id="x", status="SUCCESS", data={expose_api.KEY_RESULT: self.outcome})


def _bounded(go):
    """Run a full-toolset scenario under a 10 s deadline, so a call that never answers fails the test, not hangs it."""
    return _run(asyncio.wait_for(go(), 10))


def test_full_toolset_drag_element_expands_both_its_element_and_its_target_ref(desktop, monkeypatch):
    dispatch = _Dispatch(monkeypatch)
    slot = mcp_server._STATES[S1]

    async def go():
        snap = await slot.session.observe("", 50, None, False)
        ref = {row.label: row.ref for row in snap.rows}
        async with Client(mcp_server.build_server("full")) as client:
            return await client.call_tool(
                "drag_element", {"session_id": S1, "element": ref["Add Event"], "target": ref["Calendar"]},
            )

    _bounded(go)

    (sid, keyword, params), = dispatch.calls
    assert (sid, keyword) == (S1, "drag_element")
    assert '//button[@name="Add Event"]' in params["element"]
    assert '//window[@name="Calendar"]' in params["target"]
    assert slot.session.refs.latest is None  # a drag may move the screen, so its refs are dropped


def test_full_toolset_get_logs_returns_the_records_and_keeps_the_refs(desktop, monkeypatch):
    records = [{"level": "error", "source": "console", "message": "boom", "timestamp": "2026-12-06T10:00:00Z"}]
    dispatch = _Dispatch(monkeypatch, outcome=records)
    slot = mcp_server._STATES[S1]
    issued = object()
    slot.session.refs.latest = issued

    async def go():
        async with Client(mcp_server.build_server("full")) as client:
            return await client.call_tool("get_logs", {"session_id": S1, "level": "error"})

    reply = _bounded(go)

    (_, keyword, params), = dispatch.calls
    assert (keyword, params["level"]) == ("get_logs", "error")
    assert json.loads(_shown(reply)) == records  # the same JSON text the full toolset sends for a list result
    assert slot.session.refs.latest is issued  # a read-only keyword leaves the refs


def test_full_toolset_server_still_lists_the_session_logs_resource():
    server = mcp_server.build_server("full")
    templates = {t.uri_template for t in _run(server._list_resource_templates())}

    assert "optics://session/{session_id}/logs" in templates


def test_a_full_toolset_call_on_one_session_runs_while_another_session_is_still_running(desktop, monkeypatch):
    dispatch = _Dispatch(monkeypatch)
    dispatch.hold.add(S1)
    agent = SimpleNamespace(expand_refs=lambda keyword, params: params, refs=SimpleNamespace(latest=None))
    monkeypatch.setitem(mcp_server._STATES, "s2", mcp_server._Slot(agent, _no_screenshot, owner="client"))
    monkeypatch.setitem(expose_api.session_manager.sessions, "s2", object())
    monkeypatch.setenv(mcp_server.ENV_CALL_TIMEOUT_S, "60")

    async def go():
        async with Client(mcp_server.build_server("full")) as client:
            first = asyncio.ensure_future(client.call_tool("press_element", {"session_id": S1, "element": "Add Event"}))
            while not dispatch.calls:
                await asyncio.sleep(0)
            other = await asyncio.wait_for(client.call_tool("go_back", {"session_id": "s2"}), 5)
            still_running = not first.done()
            dispatch.release.set()
            return other, still_running, await first

    other, still_running, first = _bounded(go)

    assert still_running
    assert [(s, k) for s, k, _ in dispatch.calls] == [(S1, "press_element"), ("s2", "go_back")]
    assert dispatch.finished == ["s2", S1]
    assert _shown(other) == _shown(first) == "done"
    for sid in (S1, "s2"):
        slot = mcp_server._STATES[sid]
        assert (slot.busy, slot.running, slot.lock.locked()) == (False, 0, False)
