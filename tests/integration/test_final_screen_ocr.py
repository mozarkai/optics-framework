"""Exercise the camera and OCR protocols through a normal project run."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from xml.etree import ElementTree

import cv2
import numpy as np
import pytest

pytestmark = pytest.mark.black_box

DRIVERS = [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]
RULES = "error_code,match_string,description,severity\nERR_SESSION,Session expired,Sign in again,critical\n"
OCR_TOKEN = "ocr-login-7f3a91"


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
            if self.path.endswith(".jpg"):
                self.send_payload(b"unreadable image" if self.path == "/bad.jpg" else image.tobytes(), "image/jpeg")
            else:
                self.send_payload(b"<!doctype html><h1>Home is ready</h1>", "text/html")

        def do_POST(self):
            requests[self.path] += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/failed/detect-text":
                self.send_error(503)
                return
            if self.path == "/login/detect-text" and self.headers["Authorization"] != f"Bearer {OCR_TOKEN}":
                self.send_error(401)
                return
            if self.path == "/moved/detect-text":
                self.send_response(307)
                self.send_header("Location", "/login/detect-text")
                self.end_headers()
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


@pytest.mark.parametrize(
    ("ocr", "token", "code", "logins"),
    [("/login", OCR_TOKEN, "ERR_SESSION", 1), ("/login", "expired-5510ce", "X0401", 1),
     ("/moved", OCR_TOKEN, "X0401", 0), ("/login", f"{OCR_TOKEN}\n", "X0401", 0)],
    ids=["accepted", "refused", "redirected", "unsendable"],
)
def test_remote_ocr_logs_in_with_its_headers_and_keeps_them_out_of_the_output(tmp_path, cli, chromium, screen_server, monkeypatch,
                                                                             ocr, token, code, logins):
    origin, requests = screen_server
    monkeypatch.setenv("SCREEN_READER", f"Bearer {token}")
    (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1\nOpen,Launch App,{origin}/\n", encoding="utf-8")
    config = {**_camera(origin, "/screen.jpg", ocr), "log_level": "DEBUG", "file_log": True}
    config["text_detection"][0]["remote_ocr"]["capabilities"] = {"headers": {"Authorization": "$SCREEN_READER"}}

    result, report, output = _execute(cli, tmp_path, config, "test_case,test_step\nCheckout,Open\n")

    assert [row.get("code") for row in report.findall(".//testcase/*") if row.tag in ("error", "failure")] == [code]
    assert requests["/login/detect-text"] == logins
    written = [result.stdout, result.stderr, *(path.read_text(encoding="utf-8", errors="replace") for path in output.rglob("*") if path.is_file())]
    assert [text for text in written if token.strip() in text] == []
    assert any("over plain http" in text for text in written)
    assert any("the redirect is not followed" in text for text in written) == (ocr == "/moved")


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
