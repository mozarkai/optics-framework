"""On-screen errors on every front end: the last screen of a run, and Assert No Screen Errors on a page or a camera frame."""
import asyncio
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace
from xml.etree import ElementTree

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionStatus, LiveController
from tests.integration.test_devices_sdk import PHONES, RATE_US, RIDE

pytestmark = pytest.mark.black_box

DRIVERS = [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]
RULES = "error_code,match_string,description,severity\nERR_SESSION,Session expired,Sign in again,critical\n"


@pytest.fixture
def screen_server():
    requests = Counter()
    _, image = cv2.imencode(".jpg", np.full((64, 96, 3), 240, dtype=np.uint8))
    word = {"text": "Session", "bbox": [[0, 0], [30, 0], [30, 12], [0, 12]]}
    expired = {"text": "expired", "bbox": [[35, 0], [62, 0], [62, 12], [35, 12]]}

    class Handler(BaseHTTPRequestHandler):
        def send_payload(self, payload, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            requests[self.path] += 1
            if self.path.startswith("/expired"):
                self.send_payload(b"<!doctype html><h1>Session expired</h1>", "text/html")
            elif self.path.endswith(".jpg"):
                self.send_payload(b"unreadable image" if self.path == "/bad.jpg" else image.tobytes(), "image/jpeg")
            else:
                self.send_payload(b"<!doctype html><h1>Home is ready</h1>", "text/html")

        def do_POST(self):
            requests[self.path] += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/failed/detect-text":
                self.send_error(503)
                return
            results = [] if self.path == "/blank/detect-text" else [word, expired]
            self.send_payload(json.dumps({"results": results}).encode(), "application/json")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def _camera(origin, frame, ocr):
    return {
        "driver_sources": DRIVERS,
        "elements_sources": [{"camera_screenshot": {"enabled": True, "capabilities": {"url": origin + frame}}}],
        "text_detection": [{"remote_ocr": {"enabled": True, "url": origin + ocr}}] if ocr else [],
    }


BROWSER = {
    "driver_sources": DRIVERS,
    "elements_sources": [{name: {"enabled": True}} for name in ("playwright_find_element", "playwright_page_source", "playwright_screenshot")],
}
DEFINITIONS = {"ERR_SESSION": {"match_string": "Session expired", "description": "Sign in again", "severity": "critical"}}
SHOWN = "ERR_SESSION | critical | Session expired | Sign in again"
UNCHECKED = "The screen was not checked for errors: "
# What the screen is read from, the page the browser is on, and the code and message of Assert No Screen Errors there (None: it passes).
SCREENS = {
    "page-error": (lambda origin: BROWSER, "/expired", ("E0401", SHOWN)),
    "page-healthy": (lambda origin: BROWSER, "/", None),
    "camera-error": (lambda origin: _camera(origin, "/screen.jpg", "/read"), "/", ("E0401", SHOWN)),
    "camera-healthy": (lambda origin: _camera(origin, "/screen.jpg", "/blank"), "/", None),
    "camera-bad-frame": (lambda origin: _camera(origin, "/bad.jpg", "/read"), "/", ("E0303", UNCHECKED)),
    "camera-ocr-failed": (lambda origin: _camera(origin, "/screen.jpg", "/failed"), "/", ("X0401", UNCHECKED)),
    "camera-no-ocr": (lambda origin: _camera(origin, "/screen.jpg", ""), "/", ("E0501", UNCHECKED)),
}
every_screen = pytest.mark.parametrize("screen", SCREENS)


def _execute(cli, folder, config, cases, *, rules=True):
    (folder / "config.yaml").write_text(json.dumps({"halt_duration": 0, **config}), encoding="utf-8")
    (folder / "test_cases.csv").write_text(cases, encoding="utf-8")
    if rules:
        (folder / "error_definitions.csv").write_text(RULES, encoding="utf-8")
    result = cli("execute", str(folder), "--output", "jsonl")
    output = folder / "execution_output"
    return result, ElementTree.parse(output / "junit_output.xml"), output


@pytest.mark.parametrize(
    ("frame", "ocr", "save", "rules", "exit_code", "tag", "code", "frames", "reads"),
    [
        ("/screen.jpg", "/read", True, True, 1, "failure", "ERR_SESSION", 1, 1),
        ("/screen.jpg", "/read", False, True, 1, "failure", "ERR_SESSION", 1, 1),
        ("/screen.jpg", "/blank", True, True, 0, None, None, 1, 1),
        ("/bad.jpg", "/read", True, True, 1, "error", "E0303", 1, 0),
        ("/screen.jpg", "/failed", True, True, 1, "error", "X0401", 1, 1),
        ("/screen.jpg", "", True, True, 1, "error", "E0501", 1, 0),
        ("/screen.jpg", "/read", True, False, 0, None, None, 1, 0),
        ("/screen.jpg", "/read", False, False, 0, None, None, 0, 0),
    ],
    ids=["error", "transient", "blank", "bad-frame", "ocr-failed", "no-ocr", "no-rules", "no-rules-or-captures"],
)
def test_final_screen_ocr_verdict_and_acquisitions(tmp_path, cli, chromium, screen_server, frame, ocr, save, rules,
                                                   exit_code, tag, code, frames, reads):
    origin, requests = screen_server
    (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1\nOpen,Launch App,{origin}/\n", encoding="utf-8")
    config = {**_camera(origin, frame, ocr), "save_captures": save}

    result, report, output = _execute(cli, tmp_path, config, "test_case,test_step\nCheckout,Open\n", rules=rules)

    assert result.returncode == exit_code, result.stdout
    assert report.find(".//testcase[@name='Checkout']").get("status") == "PASS"
    diagnostics = [(row.tag, row.get("code")) for row in report.findall(".//testcase/*") if row.tag in ("error", "failure")]
    assert diagnostics == ([(tag, code)] if tag else [])
    assert (requests[frame], requests[ocr + "/detect-text"]) == (frames, reads)
    assert len(list(output.glob("*-end_of_run.jpg"))) == int(save and frame != "/bad.jpg")


def test_mixed_final_screens_attribute_the_error_to_the_camera_device(tmp_path, cli, chromium, screen_server):
    origin, requests = screen_server
    (tmp_path / "modules.csv").write_text(
        f"module_name,module_step,param_1\nOpen,Launch App,{origin}/\nClose,Close And Terminate App,\n", encoding="utf-8",
    )
    config = {
        "devices": {
            "Camera": _camera(origin, "/screen.jpg", "/read"),
            "Browser": {"driver_sources": DRIVERS, "elements_sources": [{"playwright_page_source": {"enabled": True}}]},
        },
    }
    cases = ("test_case,test_step,device\nCheckout,Open,Camera\nHome,Open,Browser\n"
             "Suite Teardown,Close,Camera\nSuite Teardown,Close,Browser\n")

    result, report, output = _execute(cli, tmp_path, config, cases)

    assert result.returncode == 1, result.stdout
    assert [(row.get("name"), row.get("status")) for row in report.iter("testcase")] == [
        ("Checkout", "PASS"), ("Home", "PASS"), ("Suite Teardown", "PASS"), ("on-screen-error-detection", "FAIL"),
    ]
    [failure] = report.findall(".//failure")
    assert (failure.get("device"), failure.get("code"), failure.get("message")) == (
        "Camera", "ERR_SESSION", "Camera | ERR_SESSION | critical | Session expired | Sign in again",
    )
    assert (requests["/screen.jpg"], requests["/read/detect-text"]) == (1, 1)
    assert [path.name.split("-")[-1] for path in output.glob("*-end_of_run_*.jpg")] == ["end_of_run_Camera.jpg"]


def test_sdk_capture_and_detect_reads_camera_only_screen(chromium, screen_server):
    from optics_framework.optics import Optics

    origin, requests = screen_server
    optics = Optics(_camera(origin, "/screen.jpg", "/read"))
    try:
        optics.launch_app(f"{origin}/")
        optics.add_error_definitions({"ERR_SESSION": {"match_string": "Session expired", "description": "Sign in again", "severity": "critical"}})
        errors = optics.capture_and_detect()
    finally:
        optics.quit()

    assert [err["error_code"] for err in errors] == ["ERR_SESSION"]
    assert (requests["/screen.jpg"], requests["/read/detect-text"]) == (1, 1)


def test_pool_incomplete_ocr_check_fails_without_marking_device_lost(tmp_path, cli, chromium, screen_server):
    origin, _ = screen_server
    (tmp_path / "modules.csv").write_text(
        f"module_name,module_step,param_1\nOpen,Launch App,{origin}/\nClose,Close And Terminate App,\n", encoding="utf-8",
    )
    config = {"halt_duration": 0, "devices": {"Camera": _camera(origin, "/screen.jpg", "/failed")}}
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCheckout,Open\nSuite Teardown,Close\n", encoding="utf-8")
    (tmp_path / "error_definitions.csv").write_text(RULES, encoding="utf-8")

    result = cli("execute", str(tmp_path), "--on", "Camera", "--output", "plain")
    output = tmp_path / "execution_output"
    report = ElementTree.parse(output / "junit_output.xml")
    html = (output / "report.html").read_text(encoding="utf-8")

    assert result.returncode == 1, result.stdout
    assert [(row.get("name"), row.get("status")) for row in report.iter("testcase")] == [
        ("Checkout", "PASS"), ("Suite Teardown", "PASS"), ("on-screen-error-check-incomplete", "ERROR"),
    ]
    [error] = report.findall(".//error")
    assert error.get("code") == "X0401"
    assert '"on-screen-error-check-incomplete on Camera" on Camera' not in result.stdout
    assert "lost:" not in result.stdout
    assert "lost:" not in html


def test_save_screenshot_oserror_does_not_abort_final_screen_ocr(tmp_path, chromium, screen_server, monkeypatch):
    from optics_framework.common import utils
    from optics_framework.helper.execute import run_project

    origin, requests = screen_server
    (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1\nOpen,Launch App,{origin}/\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(json.dumps({"halt_duration": 0, **_camera(origin, "/screen.jpg", "/read")}), encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCheckout,Open\n", encoding="utf-8")
    (tmp_path / "error_definitions.csv").write_text(RULES, encoding="utf-8")

    def fail_save(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(utils, "save_screenshot", fail_save)

    assert run_project(str(tmp_path), use_printer=False) is False
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    diagnostics = [(row.tag, row.get("code")) for row in report.findall(".//testcase/*") if row.tag in ("error", "failure")]
    assert diagnostics == [("failure", "ERR_SESSION")]
    assert (requests["/screen.jpg"], requests["/read/detect-text"]) == (1, 1)


@pytest.fixture
def client(monkeypatch, chromium):
    """A serve client on the server's own machine, which may read a camera."""
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client:
        yield client
    expose_api.session_manager.terminate_all()


def _step(client, session_id, keyword, *params):
    return client.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword, "params": list(params)})


@every_screen
def test_a_serve_session_checks_its_screen_for_the_errors_of_its_start_call(client, screen_server, screen):
    origin, _ = screen_server
    sources, page, expected = SCREENS[screen]
    started = client.post("/v1/sessions/start", json={**sources(origin), "error_definitions": DEFINITIONS}).json()["session_id"]
    _step(client, started, "Launch App", origin + page)
    reply = _step(client, started, "Assert No Screen Errors")

    if expected is None:
        assert reply.status_code == 200, reply.text
        return
    code, message = expected
    detail = reply.json()["detail"]
    assert (detail["code"], message in detail["message"]) == (code, True), reply.text
    errors = detail["details"]["errors"] if code == "E0401" else None
    assert errors == ([{"error_code": "ERR_SESSION", "matched_on": "match_string", **DEFINITIONS["ERR_SESSION"]}] if code == "E0401" else None)


def test_new_error_definitions_reach_a_running_session_and_bad_ones_leave_the_old(client, screen_server):
    origin, _ = screen_server
    started = client.post("/v1/sessions/start", json=BROWSER).json()["session_id"]
    _step(client, started, "Launch App", origin + "/expired")

    def replaced(definitions):
        reply = client.put(f"/v1/sessions/{started}/error_definitions", json={"error_definitions": definitions})
        checked = _step(client, started, "Assert No Screen Errors")
        return reply.status_code, checked.status_code, SHOWN in checked.text

    unset = _step(client, started, "Assert No Screen Errors")
    assert (unset.status_code, "no error definitions" in unset.text) == (400, True)
    assert replaced(DEFINITIONS) == (200, 500, True)
    for bad in ({"OTHER": {"match_text": "Other"}}, {"OTHER": {"match_string": " "}}, {"OTHER": {"match_string": "Other", "level": "high"}}, {" ": {"match_string": "Other"}},
                {" OTHER ": {"match_string": "Payment failed"}, "OTHER": {"match_string": "Other"}}):
        assert replaced(bad) == (400, 500, True), bad
    assert replaced({"OTHER": {"match_string": "Payment failed"}}) == (200, 200, False)
    refused = client.post("/v1/sessions/start", json={**BROWSER, "error_definitions": {"OTHER": {"match_text": "Other"}}})
    assert (refused.status_code, "error_definitions.OTHER.match_string" in refused.text) == (400, True)


def test_a_definition_sent_to_one_phone_reaches_each_and_an_empty_page_source_is_no_clean_screen(servers, monkeypatch):
    servers["PH1"].page, servers["PH2"].page = RIDE, RATE_US
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json=PHONES).json()
        ids = {name: entry["session_id"] for name, entry in started["devices"].items()}
        client.put(f"/v1/sessions/{ids['PH1']}/error_definitions", json={"error_definitions": {"RATE": {"match_string": "rate us"}}})
        shown = {name: _step(client, session_id, "Assert No Screen Errors").status_code for name, session_id in ids.items()}
        servers["PH1"].page = ""
        blind = _step(client, ids["PH1"], "Assert No Screen Errors")
        client.delete(f"/v1/sessions/{started['session_id']}/stop")

    assert shown == {"PH1": 200, "PH2": 500}
    assert (blind.status_code, UNCHECKED in blind.text) == (400, True), blind.text


@pytest.mark.parametrize(("page", "sources", "said"), [
    ("/expired", None, SHOWN),
    ("/", None, None),
    ("/", ["playwright_screenshot"], UNCHECKED),
], ids=["error", "healthy", "no-ocr"])
async def test_an_mcp_agent_checks_the_screen_for_the_errors_it_named_at_the_start(monkeypatch, chromium, screen_server, page, sources, said):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server

    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    origin, _ = screen_server
    async with fastmcp.Client(build_server("core")) as agent:
        await agent.call_tool("start_session", {
            "driver": "playwright", "app": origin + page, "capabilities": {"headless": True}, "elements_sources": sources,
            "text_detection": [], "error_definitions": DEFINITIONS,
        }, raise_on_error=False)
        reply = await agent.call_tool("run_keyword", {"keyword": "assert_no_screen_errors"}, raise_on_error=False)
        await agent.call_tool("terminate_session", {})
    text = reply.content[0].text
    assert (reply.is_error, (said or "run_keyword") in text) == (said is not None, True), text


def _project(folder, config, steps, cases="test_case,test_step\nCheckout,Open\n"):
    folder.mkdir(exist_ok=True)
    (folder / "config.yaml").write_text(json.dumps({"halt_duration": 0, **config}), encoding="utf-8")
    (folder / "test_cases.csv").write_text(cases, encoding="utf-8")
    rows = "".join(f"{module},{step},{param}\n" for module, step, param in steps)
    (folder / "modules.csv").write_text("module_name,module_step,param_1\n" + rows, encoding="utf-8")
    (folder / "elements.csv").write_text("Element_Name,Element_ID\nheading,css=h1\n", encoding="utf-8")
    (folder / "error_definitions.csv").write_text(RULES, encoding="utf-8")
    return folder


@pytest.mark.usefixtures("pt_app_session", "chromium")
def test_live_checks_the_screen_for_the_errors_of_the_project(tmp_path, screen_server, monkeypatch):
    origin, _ = screen_server
    tui = live_tui.LiveTUI(LiveController(str(_project(tmp_path, BROWSER, [("Open", "Launch App", origin)]))))
    monkeypatch.setattr(live_tui, "get_app", lambda: SimpleNamespace(invalidate=lambda: None, create_background_task=asyncio.run))
    try:
        for step in (f"launch_app {origin}/", "assert_no_screen_errors", f"launch_app {origin}/expired", "assert_no_screen_errors"):
            tui._submit(step)
    finally:
        tui.controller.teardown()
    assert [entry.status for entry in tui.entries] == [ActionStatus.PASS] * 3 + [ActionStatus.FAIL]
    assert SHOWN in tui.entries[-1].message


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_a_step_catches_an_error_that_is_gone_by_the_last_screen(tmp_path, cli, chromium, screen_server, runner):
    origin, _ = screen_server
    _project(tmp_path, BROWSER, [
        ("Open", "Launch App", origin + "/expired"), ("Open", "Assert No Screen Errors", ""), ("Home", "Launch App", origin + "/"),
        ("Home", "Assert No Screen Errors", ""),
    ], "test_case,test_step\nCheckout,Open\nLater,Home\n")
    result = cli("execute", str(tmp_path), "--runner", runner, "--output", "jsonl")
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    assert (result.returncode, {row.get("name"): row.get("status") for row in report.iter("testcase")}) == (
        1, {"Checkout": "FAIL", "Later": "PASS"}), result.stdout
    assert SHOWN in report.find(".//failure").get("message")


GENERATED = {"pytest": ["pytest", "-q", "-p", "no:cacheprovider"], "robot": ["robot", "--output", "NONE", "--log", "NONE", "--report", "NONE"]}
TWO_DEVICES = {"devices": {"PH1": BROWSER, "PH2": BROWSER}}
CLOSING = "Suite Teardown,Close"


@pytest.mark.parametrize("framework", GENERATED)
@pytest.mark.parametrize(("config", "pages", "cases", "caught"), [
    (BROWSER, ["/", "/expired"], ["Checkout,Open0", "Checkout,Open1", CLOSING], 1),
    (BROWSER, ["/expired", "/"], ["Refused,Open0", "Checkout,Open1", CLOSING], 0),
    (TWO_DEVICES, ["/expired", "/", "/expired"], ["Rider,Open0,PH1", "Rider,Open1,PH1", "Driver,Open2,PH2", CLOSING + ",PH1", CLOSING + ",PH2"], 1),
    (TWO_DEVICES, ["/expired", "/expired", "/"], ["Rider,Open0,PH1", "Driver,Open1,PH2", "Driver,Open2,PH2"], 1),
    (TWO_DEVICES, ["/expired", "/", "/"], ["Rider,Open0,PH1", "Driver,Open2,PH2", "Rider Again,Open1,PH1"], 0),
], ids=["error-before-teardown", "healthy-last-screen", "second-device", "first-device", "device-used-twice"])
def test_a_generated_suite_gives_the_last_screen_the_verdict_of_the_run(tmp_path, cli, chromium, screen_server, framework, config, pages, cases, caught):
    if framework == "robot":
        pytest.importorskip("robot")
    origin, _ = screen_server
    folder = _project(tmp_path / "shop", config, [
        *((f"Open{number}", "Launch App", origin + page) for number, page in enumerate(pages)), ("Close", "Close And Terminate App", ""),
    ("Wait", "Sleep", "0"),
    ], f"test_case,test_step{',device' if 'devices' in config else ''}\n" + "\n".join(cases) + "\n")
    ran_by_optics = cli("execute", str(folder), "--output", "none").returncode
    made = cli("generate", str(folder), "--framework", framework)
    suite = next((folder / "generated" / "Tests").glob("test_*.*"))
    ran = subprocess.run([sys.executable, "-m", *GENERATED[framework], suite.name], cwd=suite.parent, capture_output=True, text=True,
                         env={**os.environ, "COLUMNS": "400"}, timeout=180)
    said = ran.stdout + ran.stderr
    codes = set(re.findall(r"OpticsError: (\w+): ", said))
    assert (ran_by_optics, made.returncode, ran.returncode, SHOWN in said, codes) == (
        caught, 0, caught, bool(caught), {"E0401"} if caught else set()), said[-3000:]


@pytest.mark.parametrize("framework", GENERATED)
def test_a_project_without_error_definitions_generates_no_check(tmp_path, cli, framework):
    folder = _project(tmp_path / "shop", BROWSER, [("Open", "Launch App", "http://localhost/")])
    (folder / "error_definitions.csv").unlink()
    made = cli("generate", str(folder), "--framework", framework)
    text = next((folder / "generated" / "Tests").glob("test_*.*")).read_text(encoding="utf-8")
    assert (made.returncode, "screen" in text.replace("playwright_screenshot", "").lower(), "error_definitions" in text) == (0, False, False)


def test_a_secret_in_an_error_text_is_masked_in_the_reply(client, screen_server):
    origin, _ = screen_server
    started = client.post("/v1/sessions/start", json={**BROWSER, "error_definitions": DEFINITIONS}).json()["session_id"]
    _step(client, started, "Launch App", origin + "/expired")
    _step(client, started, "Assert Text", "css=h1", "@:Session expired")
    reply = _step(client, started, "Assert No Screen Errors")
    assert (reply.json()["detail"]["code"], "ERR_SESSION | critical | **** | Sign in again" in reply.text, "Session expired" in reply.text) == (
        "E0401", True, False), reply.text


def test_the_sdk_masks_the_secrets_of_the_session_it_checks_not_of_the_one_used_last(chromium, screen_server):
    from optics_framework.optics import Optics

    origin, _ = screen_server
    checked, other = Optics(BROWSER), Optics(BROWSER)
    try:
        checked.add_error_definitions(DEFINITIONS)
        checked.store_element("password", "Session expired")
        checked.launch_app(origin + "/expired")
        other.store_element("password", "another-secret-value")
        other.launch_app(origin + "/")
        with pytest.raises(OpticsError) as caught:
            checked.assert_no_screen_errors()
    finally:
        checked.quit()
        other.quit()
    assert (caught.value.code, "Session expired" in caught.value.message, "****" in caught.value.message) == (Code.E0401, False, True)


def _generate_and_run(cli, folder, framework):
    made = cli("generate", str(folder), "--framework", framework)
    suite = next((folder / "generated" / "Tests").glob("test_*.*"))
    ran = subprocess.run([sys.executable, "-m", *GENERATED[framework], suite.name], cwd=suite.parent, capture_output=True, text=True,
                         env={**os.environ, "COLUMNS": "400"}, timeout=180)
    return made.returncode, ran.returncode, ran.stdout + ran.stderr


def test_a_generated_pytest_suite_runs_a_suite_teardown_written_mid_file_last(tmp_path, cli, chromium, screen_server):
    origin, _ = screen_server
    # The teardown leaves the error page and the case after it changes nothing: optics execute reads the error before the teardown.
    folder = _project(tmp_path / "shop", BROWSER, [("Open", "Launch App", origin + "/expired"), ("Leave", "Launch App", origin + "/"),
                                                    ("Wait", "Sleep", "0")],
                      "test_case,test_step\nCheckout,Open\nSuite Teardown,Leave\nLater,Wait\n")
    ran_by_optics = cli("execute", str(folder), "--output", "none").returncode
    made, ran, said = _generate_and_run(cli, folder, "pytest")
    assert (ran_by_optics, made, ran, SHOWN in said) == (1, 0, 1, True), said[-3000:]


def test_a_case_named_like_the_screen_check_keeps_its_own_generated_test(tmp_path, cli, chromium, screen_server):
    origin, _ = screen_server
    folder = _project(tmp_path / "shop", BROWSER, [("Open", "Launch App", origin + "/")], "test_case,test_step\non-screen-error-detection,Open\n")
    made, ran, said = _generate_and_run(cli, folder, "pytest")
    assert (made, ran, re.search(r"(\d+) passed", said)[1]) == (0, 0, "2"), said[-3000:]


def test_a_module_named_like_the_registering_keyword_leaves_the_generated_robot_setup_alone(tmp_path, cli, chromium, screen_server):
    pytest.importorskip("robot")
    origin, _ = screen_server
    folder = _project(tmp_path / "shop", BROWSER, [("Add Error Definitions", "Launch App", origin + "/expired")],
                      "test_case,test_step\nCheckout,Add Error Definitions\n")
    made, ran, said = _generate_and_run(cli, folder, "robot")
    assert (made, ran, SHOWN in said, "expected 0 arguments" in said) == (0, 1, True, False), said[-3000:]
