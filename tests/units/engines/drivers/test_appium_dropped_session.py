"""What a step reports when the Appium hub answers it with an error, in each form hubs write one.

W3C servers write ``{"value": {"error": ...}}``. JSON Wire hubs, BrowserStack's among them, write a numeric ``status`` and
the ``sessionId`` the reply is for, and no ``error``. Whatever the form and the keyword:
- a reply for a session the hub no longer has errors the step, so the run reports a lost device;
- any other failed reply fails the step; no failed reply passes one.
"""
import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

import pytest

from optics_framework.common import utils
from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

PAGE = ('<hierarchy rotation="0"><android.widget.EditText class="android.widget.EditText" text="Search Wikipedia" '
        'content-desc="" resource-id="in.app:id/search" bounds="[0,0][200,80]"/></hierarchy>')

# The first command of each keyword is answered with the reply under test.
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
}


def _hub(reply):
    """A hub that answers every command of its first session with ``reply`` (an HTTP status and a body), and the
    commands of a session started after it as a live session does. ``Hub.sessions`` counts the sessions started."""
    class Hub(BaseHTTPRequestHandler):
        sessions = 0

        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.command == "POST" and self.path == "/session":
                Hub.sessions += 1
                status, body = 200, {"value": {"sessionId": f"s{Hub.sessions}", "capabilities": {"platformName": "Android"}}}
            elif self.command == "DELETE":
                status, body = 200, {"value": None}
            elif self.path.startswith("/session/s1/"):
                status, body = reply
            elif self.path.endswith("/window/rect"):
                status, body = 200, {"value": {"x": 0, "y": 0, "width": 1080, "height": 2340}}
            elif self.path.endswith("/source"):
                status, body = 200, {"value": PAGE}
            else:
                status, body = 200, {"value": None}
            payload = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = _answer

        def log_message(self, *args):
            pass
    return Hub


@pytest.fixture
def step_on_hub(tmp_path, monkeypatch):
    """Runs ``step`` on PH1 behind a ``_hub`` that answers with ``reply``; gives back whether the run passed, the status
    of its test case and how many sessions the hub started."""
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    # A screenshot that failed is tried again after a pause, for hubs that send a cut payload; no pause is needed here.
    monkeypatch.setattr(utils, "BASE64_SCREENSHOT_RETRY_BACKOFF_S", 0)

    def run(step, reply):
        hub = _hub(reply)
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        (tmp_path / "config.yaml").write_text(
            "elements_sources:\n  - appium_find_element: {enabled: true}\n  - appium_page_source: {enabled: true}\n"
            "  - appium_screenshot: {enabled: true}\ndevices:\n  PH1:\n    driver_sources:\n"
            f"      - appium: {{enabled: true, url: 'http://127.0.0.1:{server.server_port}', "
            "capabilities: {platformName: Android, appPackage: in.app}}\n")
        (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nCase,Step,PH1\n")
        (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1,param_2,param_3,param_4\nStep,{step}\n")
        try:
            passed = run_project(str(tmp_path), use_printer=False)
        finally:
            server.shutdown()
        case = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase")
        return passed, case.get("status"), hub.sessions
    return run


def _rows(replies, steps=STEPS):
    return [pytest.param(steps[step], replies[reply], id=f"{step} / {reply}")
            for step, reply in itertools.product(steps, replies)]


@pytest.mark.parametrize(("step", "reply"), _rows(SESSION_GONE))
def test_a_step_on_a_session_the_hub_no_longer_has_errors_as_a_lost_device(step_on_hub, step, reply):
    assert step_on_hub(step, reply) == (False, "ERROR", 1)


@pytest.mark.parametrize("reply", SESSION_GONE.values(), ids=SESSION_GONE)
def test_launch_app_on_a_session_the_hub_no_longer_has_starts_another(step_on_hub, reply):
    assert step_on_hub("Launch App", reply) == (True, "PASS", 2)


# A swipe that the server refuses passes today, as the keyword says it does whether or not anything moved.
@pytest.mark.parametrize(("step", "reply"), _rows(SESSION_KEPT, {k: v for k, v in STEPS.items() if "swipe" not in k}))
def test_a_step_the_hub_fails_for_a_session_it_still_has_fails(step_on_hub, step, reply):
    assert step_on_hub(step, reply) == (False, "FAIL", 1)
