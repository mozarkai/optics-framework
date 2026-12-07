"""What a step reports when the Appium hub answers it with an error, in each form hubs write one.

W3C servers write ``{"value": {"error": ...}}``. JSON Wire hubs, BrowserStack's among them, write a numeric ``status`` and
the ``sessionId`` the reply is for, and no ``error``. Whatever the form and the keyword:
- a reply for a session the hub no longer has errors the step, whichever of its commands meets it, so the run reports
  a lost device;
- any other failed reply fails the step; no failed reply passes one.
"""
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from xml.etree import ElementTree

import pytest

from optics_framework.common import utils
from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

PAGE = ('<hierarchy rotation="0"><android.widget.EditText class="android.widget.EditText" text="Search Wikipedia" '
        'content-desc="" resource-id="in.app:id/search" bounds="[0,0][200,80]"/></hierarchy>')

STEPS = {
    "tap": "Press By Coordinates,5,5",
    "swipe": "Swipe,100,100,up,50",
    "swipe from element": "Swipe From Element,Search Wikipedia,up,50",
    "scroll": "Scroll,down",
    "key": "Press Keycode,66",
    "back": "Go Back",
    "read text": "Get Text,Search Wikipedia",
    "type": "Enter Text,Search Wikipedia,hello",
    "press element": "Press Element,Search Wikipedia",
    "assert": "Assert Presence,Search Wikipedia,1",
    "screenshot": "Capture Screenshot",
    "screen elements": "Get Screen Elements",
}


def _json_wire(status, session_id, message="Session not started or terminated"):
    return {"value": {"message": message}, "sessionId": session_id, "status": status}


SESSION_GONE = {
    "W3C invalid session id": (404, {"value": {"error": "invalid session id", "message": "x", "stacktrace": ""}}),
    # The reply BrowserStack's hub sent on 2026-12-03 for a session it had dropped at its idle timeout.
    "BrowserStack (JSON Wire 13, no session named)": (404, _json_wire(13, "")),
    "JSON Wire 13, session null": (404, _json_wire(13, None)),
    "JSON Wire 13, no session named, HTTP 500": (500, _json_wire(13, "")),
    "JSON Wire 6 NoSuchDriver": (404, _json_wire(6, "s1", "Session [s1] was terminated due to TIMEOUT")),
    "JSON Wire 6 NoSuchDriver, HTTP 500": (500, _json_wire(6, "s1", "gone")),
    "any wording, no session named": (404, _json_wire(13, "", "Sitzung beendet")),
    "no message, no session named": (404, {"value": {}, "sessionId": "", "status": 13}),
}
SESSION_KEPT = {
    "JSON Wire 13 for this session": (500, _json_wire(13, "s1", "An unknown server-side error occurred")),
    "W3C unknown error": (500, {"value": {"error": "unknown error", "message": "boom", "stacktrace": ""}}),
    "not JSON (a proxy's 502)": (502, "<html><body>Bad Gateway</body></html>"),
    # A JSON Wire code that names an error, here "no such element", says the command ran, so the session is there even
    # when the hub leaves sessionId out; a lookup that misses must stay a miss for the fallback ladder.
    "JSON Wire 7, no session named": (404, _json_wire(7, None, "An element could not be located on the page")),
    "JSON Wire 9 unknown command, no session named": (404, _json_wire(9, None, "Method is not implemented")),
    "1-key JSON gateway error": (429, {"error": "rate_limit_exceeded"}),
}


_ELEMENT = {"element-6066-11e4-a52e-4f735466cecf": "e1"}
_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAICAIAAABRUclSAAAAFElEQVR4nGP8//8/AwwwwVlU5wAANIUDDTHR7/kAAAAASUVORK5CYII="


def _live(path):
    """What a live session answers to ``path``: one text field, the PAGE's, on a 1080 x 2340 screen."""
    answers = {"/window/rect": {"x": 0, "y": 0, "width": 1080, "height": 2340}, "/source": PAGE, "/screenshot": _PNG,
               "/element": _ELEMENT, "/elements": [_ELEMENT], "/rect": {"x": 0, "y": 0, "width": 200, "height": 80},
               "/text": "Search Wikipedia", "/attribute/text": "Search Wikipedia",
               "/attribute/className": "android.widget.EditText", "/attribute/editable": "true"}
    return next((value for end, value in answers.items() if path.endswith(end)), None)


class _HubHandler(BaseHTTPRequestHandler):
    sessions = 0
    commands: list[str] = []
    reply: tuple[int, Any] = (200, {"value": None})
    live_for: float = 0

    def _route(self):
        cls = type(self)
        if self.command == "POST" and self.path == "/session":
            cls.sessions += 1
            return 200, {"value": {"sessionId": f"s{cls.sessions}", "capabilities": {"platformName": "Android"}}}
        if self.command == "DELETE":
            dropped = self.path == "/session/s1" and len(cls.commands) >= cls.live_for
            return cls.reply if dropped else (200, {"value": None})
        if self.path.startswith("/session/s1/"):
            cls.commands.append(f"{self.command} {self.path.removeprefix('/session/s1')}")
            return (200, {"value": _live(self.path)}) if len(cls.commands) <= cls.live_for else cls.reply
        return 200, {"value": _live(self.path)}

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, body = self._route()
        payload = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *args):
        pass


def _hub(reply, live_for=0):
    """A hub whose first session answers ``live_for`` commands as a live session does and every later one with
    ``reply`` (an HTTP status and a body); a session started after it stays live."""
    return type("Hub", (_HubHandler,), {"sessions": 0, "commands": [], "reply": reply, "live_for": live_for})


@pytest.fixture
def step_on_hub(tmp_path, monkeypatch):
    """Runs ``step`` on PH1 behind a ``_hub(reply, live_for)``; gives back whether the run passed, the status of its
    test case, how many sessions the hub started and the commands of the first session. With ``captures`` off the run
    takes no screenshot or page source around the step, so the commands are the step's and the end-of-run read."""
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    # A screenshot that failed is tried again after a pause, for hubs that send a cut payload; no pause is needed here.
    monkeypatch.setattr(utils, "BASE64_SCREENSHOT_RETRY_BACKOFF_S", 0)

    def run(step, reply, live_for=0, captures=True, extra_caps=""):
        hub = _hub(reply, live_for)
        with ThreadingHTTPServer(("127.0.0.1", 0), hub) as server:
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            (tmp_path / "config.yaml").write_text(
                f"save_captures: {str(captures).lower()}\n"
                "elements_sources:\n  - appium_find_element: {enabled: true}\n  - appium_page_source: {enabled: true}\n"
                "  - appium_screenshot: {enabled: true}\ndevices:\n  PH1:\n    driver_sources:\n"
                f"      - appium: {{enabled: true, url: 'http://127.0.0.1:{server.server_port}', "
                f"capabilities: {{platformName: Android, appPackage: in.app{extra_caps}}}}}\n")
            (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nCase,Step,PH1\n")
            (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1,param_2,param_3,param_4\nStep,{step}\n")
            try:
                passed = run_project(str(tmp_path), use_printer=False)
            finally:
                server.shutdown()
        case = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase")
        return passed, case.get("status"), hub.sessions, hub.commands
    return run


# Reads a keyword goes on without whatever the error, so a session dropped there passes the step and errors the next.
# Get Screen Elements keeps its boxes unscaled when the window size read fails (`utils._window_size_from_source`); utils
# sits below `session_liveness` in the layer order, so it cannot tell a dropped session from a read the server refused.
SURVIVES_A_DROP = {STEPS["screen elements"]: {"GET /window/rect"}}
BROWSERSTACK_DROP = SESSION_GONE["BrowserStack (JSON Wire 13, no session named)"]


@pytest.mark.parametrize("reply", SESSION_GONE.values(), ids=SESSION_GONE)
def test_every_dropped_session_reply_errors_as_a_lost_device(step_on_hub, reply):
    assert step_on_hub(STEPS["press element"], reply)[:3] == (False, "ERROR", 1)


@pytest.mark.parametrize("step", STEPS.values(), ids=STEPS)
def test_a_step_errors_as_a_lost_device_whichever_of_its_commands_the_hub_drops_the_session_at(step_on_hub, step):
    *live, commands = step_on_hub(step, BROWSERSTACK_DROP, live_for=math.inf, captures=False)
    assert live == [True, "PASS", 1], "the step passes on a live session"
    # The last command is the page source the run reads once its test cases are done, to look for known errors.
    outcomes = {(n + 1, command): step_on_hub(step, BROWSERSTACK_DROP, live_for=n, captures=False)[:3]
                for n, command in enumerate(commands[:-1])}
    survives = SURVIVES_A_DROP.get(step, set())
    assert outcomes == {(n, command): (True, "PASS", 1) if command in survives else (False, "ERROR", 1)
                        for n, command in outcomes}


@pytest.mark.parametrize("reply", [SESSION_GONE["W3C invalid session id"], BROWSERSTACK_DROP], ids=["w3c", "browserstack"])
def test_launch_app_on_a_session_the_hub_no_longer_has_starts_another(step_on_hub, reply):
    assert step_on_hub("Launch App", reply)[:3] == (True, "PASS", 2)


@pytest.mark.parametrize("reply", SESSION_KEPT.values(), ids=SESSION_KEPT)
def test_a_step_the_hub_fails_for_a_session_it_still_has_fails(step_on_hub, reply):
    assert step_on_hub(STEPS["press element"], reply)[:3] == (False, "FAIL", 1)


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_json_wire_no_such_element_advances_the_fallback_ladder_to_the_second_locator(tmp_path, monkeypatch, runner, capsys):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    miss = _json_wire(7, None, "An element could not be located on the page")

    class _FallbackHub(_HubHandler):
        lookups = 0

        def _route(self):
            if self.command == "POST" and self.path == "/session/s1/element":
                type(self).lookups += 1
                return (404, miss) if type(self).lookups == 1 else (200, {"value": _ELEMENT})
            return super()._route()

    with ThreadingHTTPServer(("127.0.0.1", 0), _FallbackHub) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        (tmp_path / "config.yaml").write_text(
            "save_captures: false\nfile_log: true\n"
            "elements_sources:\n  - appium_find_element: {enabled: true}\n"
            "devices:\n  PH1:\n    driver_sources:\n"
            f"      - appium: {{enabled: true, url: 'http://127.0.0.1:{server.server_port}', "
            "capabilities: {platformName: Android, appPackage: in.app}}\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nCase,Step,PH1\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nStep,Press Element,${search}\n")
        (tmp_path / "elements.csv").write_text("Element_Name,Element_ID,Element_ID_2\nsearch,//missing,id:search\n")
        try:
            passed = run_project(str(tmp_path), use_printer=False, runner=runner, output="plain")
        finally:
            server.shutdown()
    assert (passed, _FallbackHub.lookups) == (True, 2)
    keyword = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//kw[@name='Press Element']")
    assert keyword.get("fallback") == "true"
    rescue = keyword.find("fallback")
    assert rescue.attrib == {"element": "search", "locator": "id:search", "position": "2", "of": "2"}
    missed, = rescue.findall("missed")
    assert (missed.get("locator"), missed.get("position"), missed.get("code")) == ("//missing", "1", "E0201")
    assert float(missed.get("time")) >= 0
    captured = capsys.readouterr()
    assert "${search} passed on locator 2 of 2" in captured.out + captured.err
    logs = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "execution_output").glob("*.log"))
    assert "Locator health: ${search} needed a later locator in 1 step(s)" in logs


@pytest.mark.parametrize(
    ("activity", "expected_intent", "dont_stop", "expected_terminates"),
    [
        (".Main$Inner", r"in.app/.Main\$Inner", False, [("terminate_app", "in.app")]),
        (".Main$Inner", r"in.app/.Main\$Inner", True, []),
        ("in.app/.Main", "in.app/.Main", True, []),
    ],
    ids=["default_stops_app_and_escapes_inner_class", "dont_stop_skips_terminate", "whole_component"],
)
def test_first_launch_and_held_activity_intent_handling(tmp_path, monkeypatch, activity, expected_intent, dont_stop, expected_terminates):
    from optics_framework.engines.drivers import appium as appium_driver
    from tests.units.fake_appium import AppiumServer

    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    fake = AppiumServer()
    monkeypatch.setattr(appium_driver.webdriver, "Remote", fake.remote)
    yaml_activity = activity.replace("$", "$$")
    dont_stop_cap = ", dontStopAppOnReset: true" if dont_stop else ""
    (tmp_path / "config.yaml").write_text(
        "save_captures: false\n"
        "elements_sources:\n  - appium_find_element: {enabled: true}\n"
        "devices:\n  PH1:\n    driver_sources:\n"
        f"      - appium: {{enabled: true, url: 'http://127.0.0.1:4723', "
        f"capabilities: {{platformName: Android, appPackage: in.app, appActivity: '{yaml_activity}'{dont_stop_cap}}}}}\n"
    )
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nCase,Step,PH1\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step\nStep,Launch App\n")
    passed = run_project(str(tmp_path), use_printer=False)
    starts = [args[0]["intent"] for _cmd, *args in fake.commands("mobile: startActivity")]
    assert (passed, starts, fake.commands("terminate_app")) == (True, [expected_intent], expected_terminates)


def test_launch_app_after_another_step_on_connected_phone_does_not_restart_app(tmp_path, monkeypatch):
    from optics_framework.engines.drivers import appium as appium_driver
    from tests.units.fake_appium import AppiumServer

    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    fake = AppiumServer()
    monkeypatch.setattr(appium_driver.webdriver, "Remote", fake.remote)
    (tmp_path / "config.yaml").write_text(
        "save_captures: false\n"
        "elements_sources:\n  - appium_find_element: {enabled: true}\n"
        "devices:\n  PH1:\n    driver_sources:\n"
        "      - appium: {enabled: true, url: 'http://127.0.0.1:4723', "
        "capabilities: {platformName: Android, appPackage: in.app, appActivity: .Main}}\n"
    )
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nCase,Step,PH1\n")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nStep,Press By Coordinates,5,5\nStep,Launch App,,\n"
    )
    passed = run_project(str(tmp_path), use_printer=False)
    assert (passed, fake.commands("terminate_app", "mobile: startActivity")) == (True, [])
