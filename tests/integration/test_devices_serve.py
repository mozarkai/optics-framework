"""One start call of ``optics serve`` or of the MCP server that carries a devices block."""
import json
import os
import pathlib
import re
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from tests.integration.test_devices_sdk import PHONES, RATE_US, RIDE, RIDERS, STORE, _until
from tests.integration.test_workspace_stream import first_frame, serving
from tests.units.popup_helpers import rule_dict

pytestmark = pytest.mark.black_box

BROWSER = {"driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
           "elements_sources": ["playwright_find_element", "playwright_page_source", "playwright_screenshot"]}


@pytest.fixture(autouse=True)
def _no_session_outlives_its_test():
    """A test that fails part way leaves no browser, session or MCP slot for the next one."""
    yield
    expose_api.session_manager.terminate_all()
    mcp_server = sys.modules.get("optics_framework.helper.mcp_server")
    if mcp_server is not None:
        mcp_server._STATES.clear()


@pytest.fixture
def client(monkeypatch, chromium):
    """A serve client on the server's own machine, so a step can open the pages of this repository."""
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client:
        yield client


def _step(client, session_id, keyword, *params, **named):
    return client.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword, "params": named or list(params)})


def _run(client, session_id, keyword, *params, **named):
    reply = _step(client, session_id, keyword, *params, **named)
    assert reply.status_code == 200, reply.text
    return reply.json()["data"].get("result")


def _stream(client, session_id):
    """A reader of the session's workspace stream on its own thread, and the list its reply lands in."""
    replies = []
    reader = threading.Thread(daemon=True, target=lambda: replies.append(
        client.get(f"/v1/sessions/{session_id}/workspace/stream?interval_ms=500")))
    reader.start()
    return reader, replies


def _workspace(client, session_id):
    """The first screen of the session's workspace stream, read over HTTP, and the status of stopping the session."""
    with serving(expose_api.app) as url:
        screen = first_frame(url, session_id)
    return client.delete(f"/v1/sessions/{session_id}/stop").status_code, screen


def _start(client, body):
    started = client.post("/v1/sessions/start", json=body)
    assert started.status_code == 200, started.text
    return started.json()["session_id"], {device: entry["session_id"] for device, entry in started.json()["devices"].items()}


def test_one_start_call_drives_two_browsers_with_their_own_values_and_one_store(client):
    riders = {"elements_sources": BROWSER["elements_sources"], "devices": {**RIDERS["devices"], "PH1": {
        **RIDERS["devices"]["PH1"], "values": {"email": "rider@example.com", "home": "$HOME"}}}}
    group, ids = _start(client, riders)
    for session_id in ids.values():
        _run(client, session_id, "Launch App", STORE)
        _run(client, session_id, "Enter Text", "#email", "${email}")
    _run(client, ids["PH1"], "Enter Text", "#password", "${home}")
    as_written = _run(client, ids["PH1"], "Get Text", "#password")
    _run(client, ids["PH1"], "Enter Text", element="#password", text="secret", index="0")
    _run(client, ids["PH1"], "Press Element", element="Sign in")
    _run(client, ids["PH1"], "Get Text", element="#welcome p", store_as="${greeting}")
    _run(client, ids["PH2"], "Get Text", "#email", "store_as=mail")
    _run(client, ids["PH2"], "Enter Text", element="#password", text="${greeting}, ${home}, ${mail}")
    typed = [_run(client, ids[device], "Get Text", field) for device, field in [("PH1", "#email"), ("PH2", "#email"), ("PH2", "#password")]]
    variables = {device: client.get(f"/v1/sessions/{session_id}/variables").json()["variables"] for device, session_id in ids.items()}
    on_group = _step(client, group, "Get Text", "#email")
    held = _step(client, ids["PH2"], "Get Text", "#email", "store_as=home")
    ended = client.delete(f"/v1/sessions/{ids['PH1']}/stop").status_code
    after = (_step(client, ids["PH1"], "Get Text", "#email").status_code, _run(client, ids["PH2"], "Get Text", "#email"))
    on_group_screen, group_screen = _stream(client, group)
    on_group_settings = client.put(f"/v1/sessions/{group}/appium_settings", json={"settings": {"a": 1}})
    on_group_events = client.get(f"/v1/sessions/{group}/events")
    last, screen = _workspace(client, ids["PH2"])
    on_group_screen.join(timeout=30)

    assert (as_written, typed) == ("$HOME", [
        "rider@example.com", "driver@example.com", "Welcome, rider@example.com, ${home}, driver@example.com"])
    assert variables == {
        "PH1": {"greeting": ["Welcome, rider@example.com"], "mail": ["driver@example.com"], "email": ["rider@example.com"], "home": ["$HOME"]},
        "PH2": {"greeting": ["Welcome, rider@example.com"], "mail": ["driver@example.com"], "email": ["driver@example.com"]}}
    assert (on_group.status_code, on_group.json()["detail"]["code"], "PH1, PH2" in on_group.json()["detail"]["message"]) == (400, "E0501", True)
    assert (held.status_code, held.json()["detail"]["code"]) == (400, "E0403")
    assert [(reply.status_code, "E0501" in reply.text) for reply in [*group_screen, on_group_settings, on_group_events]] == [(400, True)] * 3
    assert (bool(screen["screenshot"]), "Email" in json.dumps(screen["elements"])) == (True, True)
    assert (ended, after, last) == (200, (404, "driver@example.com"), 200)


def test_a_start_call_without_the_block_replies_as_before_and_keeps_values_too(client, monkeypatch):
    monkeypatch.setenv("SERVER_SECRET", "of the server")
    started = client.post("/v1/sessions/start", json={**BROWSER, "elements_csv": "Element_Name,Element_ID\nsource,ENV:SERVER_SECRET\n"}).json()
    session_id = started["session_id"]
    _run(client, session_id, "Launch App", STORE)
    _run(client, session_id, "Enter Text", "#email", "ava@example.com")
    _run(client, session_id, "Get Text", "#email", "store_as=mail")
    _run(client, session_id, "Enter Text", "#password", "${mail} ${nobody} $${mail}")
    typed = _run(client, session_id, "Get Text", "#password")
    _run(client, session_id, "Evaluate", "${shown}", "'${mail}' + '!'")
    environment = [_step(client, session_id, "Read Data", *params) for params in [
        ("${kept}", "ENV:SERVER_SECRET"), ("${kept}", "${source}")]]
    variables = client.get(f"/v1/sessions/{session_id}/variables").json()["variables"]
    stopped, screen = _workspace(client, session_id)

    assert (sorted(started), started["status"]) == (["driver_id", "session_id", "status"], "created")
    assert [(reply.status_code, "of the server" in reply.text) for reply in environment] == [(400, False)] * 2
    assert (stopped, bool(screen["screenshot"]), "Email" in json.dumps(screen["elements"])) == (200, True, True)
    assert (typed, variables) == ("ava@example.com ${nobody} ${mail}", {
        "mail": ["ava@example.com"], "shown": ["ava@example.com!"], "source": ["ENV:SERVER_SECRET"]})


def test_a_remote_caller_cannot_open_a_local_page_through_a_value_the_session_holds(chromium):
    with TestClient(expose_api.app) as client:
        held = {**BROWSER, "elements_csv": f"Element_Name,Element_ID\npage,{STORE}\n"}
        session_id = client.post("/v1/sessions/start", json=held).json()["session_id"]
        replies = [_step(client, session_id, "Launch App", url) for url in (STORE, "${page}", "${page}#top")]
        client.delete(f"/v1/sessions/{session_id}/stop")

    assert [(reply.status_code, "cannot open file: URLs" in reply.text) for reply in replies] == [(400, True)] * 3


PHONE = PHONES["devices"]["PH1"]


def test_phones_that_the_client_left_get_no_keep_alive_command_until_its_next_call(servers, monkeypatch):
    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "0.4")
    monkeypatch.setenv("OPTICS_SERVE_CLIENT_IDLE_S", "1.2")
    kept = {name: [] for name in servers}

    for name, server in servers.items():
        server.answers["get_window_size"] = lambda name=name: kept[name].append(time.monotonic())
    through = []

    def press(_keycode):
        # The first key press lasts longer than the client's limit, and PH2 gets its commands all through it.
        if not through:
            through.append(_until(lambda before=len(kept["PH2"]): len(kept["PH2"]) >= before + 5))
    servers["PH1"].answers["press_keycode"] = press
    with TestClient(expose_api.app) as client:
        group, ids = _start(client, PHONES)
        _run(client, ids["PH1"], "Press Keycode", "4")
        left = _until(lambda: time.monotonic() - max(kept["PH1"] + kept["PH2"]) > 1.6)
        at_return = len(kept["PH2"])
        _run(client, ids["PH1"], "Press Keycode", "4")
        back = _until(lambda: len(kept["PH2"]) > at_return)
        client.delete(f"/v1/sessions/{group}/stop")
    assert (through, left, back) == ([True], True, True)


def test_rules_and_modules_sent_to_one_session_of_a_start_call_reach_every_phone(servers):
    servers["PH1"].page, servers["PH2"].page = RIDE, RATE_US
    servers["PH2"].answers["tap"] = lambda _positions: setattr(servers["PH2"], "page", RIDE)
    module = "module_name,module_step,param_1,param_2\nread code,Get Text,${code},store_as=seen\n"
    with TestClient(expose_api.app) as client:
        group, ids = _start(client, {**PHONES, "devices": {**PHONES["devices"], "PH1": {**PHONE, "values": {"pin": "1234"}}}})
        rules = client.put(f"/v1/sessions/{ids['PH1']}/popup_rules", json={"popup_rules": [rule_dict()]})
        modules = client.put(f"/v1/sessions/{group}/modules", json={
            "modules_csv": module, "elements_csv": "Element_Name,Element_ID\ncode,id:code\n"})
        refused = client.put(f"/v1/sessions/{ids['PH2']}/modules", json={
            "modules_csv": module, "elements_csv": "Element_Name,Element_ID\ncode,id:gone\npin,id:pin\n"})
        _run(client, ids["PH2"], "Execute Module", "read code")
        seen = client.get(f"/v1/sessions/{group}/variables").json()["variables"]["seen"]
        client.delete(f"/v1/sessions/{group}/stop")
    taps = {name: server.commands("tap") for name, server in servers.items()}
    closed = {name: len(server.commands("quit")) for name, server in servers.items()}
    assert (rules.status_code, modules.status_code, seen, taps, closed, expose_api.session_manager.sessions) == (
        200, 200, ["4711"], {"PH1": [], "PH2": [("tap", [(300, 350)])]}, {"PH1": 1, "PH2": 1}, {})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "E0403")


async def test_one_mcp_start_call_opens_two_browsers_that_share_one_store(monkeypatch, chromium):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)

    async with fastmcp.Client(build_server("core")) as client:
        async def call(tool, session_id="", **arguments):
            reply = await client.call_tool(tool, {**arguments, "session_id": session_id}, raise_on_error=False)
            return reply.content[0].text

        unread = await client.call_tool("start_session", {"driver": "playwright", "devices": {"PH1": {"udid": "x"}}}, raise_on_error=False)
        refused = (unread.content[0].text, dict(expose_api.session_manager.sessions))
        started = await client.call_tool("start_session", {
            "driver": "playwright", "app": STORE, "capabilities": {"headless": True},
            "devices": {"PH1": {"values": {"email": "rider@example.com"}}, "PH2": {"values": {"email": "driver@example.com"}}}})
        ids = {device: session_id for session_id, device in re.findall(r"^session (\S+) \((PH\d)", started.content[0].text, re.M)}
        for session_id in ids.values():
            await call("type_text", session_id, target="css=#email", text="${email}")
        which = await call("observe")
        await call("type_text", ids["PH1"], target="css=#password", text="secret")
        await call("tap", ids["PH1"], target="Sign in", expect_present=["Welcome, rider@example.com"])
        kept = await call("run_keyword", ids["PH1"], keyword="get_text", params={"element": "css=#welcome p", "store_as": "greeting"})
        typed = await call("type_text", ids["PH2"], target="css=#email", text="${greeting} ${nobody}", clear_first=True)
        await call("type_text", ids["PH2"], target="css=#password", text="${greeting}")
        steps = {device: json.loads((await client.read_resource(f"optics://session/{session_id}/steps"))[0].text)["modules_csv"]
                 for device, session_id in ids.items()}
        ended = await call("terminate_session", ids["PH1"])
        alone = await call("observe")
        await call("terminate_session")
    saved = sorted(file.stem for file in pathlib.Path(os.environ["OPTICS_HOME"], "mcp", "steps").glob("*.json"))

    assert ("devices: PH1.udid: " in refused[0], refused[1]) == (True, {})
    assert (sorted(ids), "2 sessions are open" in which) == (["PH1", "PH2"], True)
    assert ("result: Welcome, rider@example.com" in kept, 'Welcome, rider@example.com ${nobody}"' in typed) == (True, True)
    assert ("store_as=greeting" in steps["PH1"], "${email}" in steps["PH2"], ",${greeting} $${nobody}" in steps["PH2"]) == (True, True, True)
    assert (steps["PH2"].count("${greeting}"), saved) == (2, sorted(ids.values()))
    assert ("terminated" in ended, 'Welcome, rider@example.com ${nobody}"' in alone, expose_api.session_manager.sessions) == (True, True, {})


async def test_a_keyword_tool_types_the_value_of_its_device_and_refuses_it_in_a_url(monkeypatch, chromium):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)

    async with fastmcp.Client(build_server("full")) as client:
        async def call(tool, **arguments):
            reply = await client.call_tool(tool, arguments, raise_on_error=False)
            return " ".join(part.text for part in reply.content)

        started = await call("start_session", driver="playwright", app=STORE, capabilities={"headless": True},
                             devices={"PH1": {"values": {"email": "rider@example.com"}}})
        session_id = re.search(r"^session (\S+) \(PH1", started, re.M)[1]
        await call("launch_app", session_id=session_id, app_identifier=STORE + "?q=$${email}")
        literal = await call("execute_script", session_id=session_id, script_or_json="return location.search")
        await call("enter_text", session_id=session_id, element="css=#email", text="${email}")
        refused = await call("launch_app", session_id=session_id, app_identifier=STORE + "?q=${email}")
        typed = await call("get_text", session_id=session_id, element="css=#email")
        await call("terminate_session", session_id=session_id)

    refusal = 'cannot take a ${name} in "app_identifier"'
    assert (refusal in refused, literal, typed, expose_api.session_manager.sessions) == (True, "?q=${email}", "rider@example.com", {})


def test_serve_refuses_misspelled_devices_map_instead_of_starting_top_level():
    with TestClient(expose_api.app) as client:
        bad = client.post(
            "/v1/sessions/start",
            json={"driver_sources": ["playwright"], "devices": {"PH1": {"driver": "appium"}}},
        )
    assert bad.status_code == 422
    assert expose_api.session_manager.sessions == {}


def test_remote_caller_mock_response_preserves_ssrf_guard_and_enforces_limits(chromium, monkeypatch):
    import functools
    from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
    import requests
    from optics_framework.common.caller_policy import REMOTE_MOCK_BODY_BYTES

    fixture_dir = pathlib.Path(__file__).parent / "web_fixture"
    allowed = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=str(fixture_dir)))
    threading.Thread(target=allowed.serve_forever, daemon=True).start()

    denied_hits: list[str] = []

    class _DeniedHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            denied_hits.append(self.path)
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b"reachable")

        def log_message(self, *args):
            """No access log in the test output."""

    denied = ThreadingHTTPServer(("127.0.0.1", 0), _DeniedHandler)
    threading.Thread(target=denied.serve_forever, daemon=True).start()

    allowed_port = allowed.server_address[1]
    denied_url = f"http://127.0.0.1:{denied.server_address[1]}"
    page_url = f"http://127.0.0.1:{allowed_port}/index.html"
    assert requests.get(f"{denied_url}/control", timeout=5).text == "reachable"
    assert denied_hits == ["/control"]
    denied_hits.clear()

    monkeypatch.setenv("OPTICS_BROWSER_ALLOWED_HOSTS", f"127.0.0.1:{allowed_port}")
    try:
        with TestClient(expose_api.app) as remote_client:
            session_id = remote_client.post("/v1/sessions/start", json=BROWSER).json()["session_id"]
            try:
                _run(remote_client, session_id, "Launch App", page_url)
                _run(remote_client, session_id, "Mock Response", "**/api/mocked", "200", '{"ok": true}')
                mocked = _run(
                    remote_client,
                    session_id,
                    "Execute Script",
                    "return fetch('/api/mocked').then(r => r.text())",
                )
                blocked_denied = _run(
                    remote_client,
                    session_id,
                    "Execute Script",
                    f"return fetch('{denied_url}/secret').then(() => 'allowed', () => 'blocked')",
                )
                oversized = _step(
                    remote_client,
                    session_id,
                    "Mock Response",
                    "**/api/huge",
                    "200",
                    "x" * (REMOTE_MOCK_BODY_BYTES + 1),
                )
            finally:
                remote_client.delete(f"/v1/sessions/{session_id}/stop")
    finally:
        allowed.shutdown()
        denied.shutdown()

    assert mocked == '{"ok": true}'
    assert blocked_denied == "blocked"
    assert denied_hits == []
    assert (oversized.status_code, oversized.json()["detail"]["code"]) == (400, "E0501")
