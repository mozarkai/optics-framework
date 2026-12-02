from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.helper import execute as execute_module


def _make_project(tmp_path, config_text):
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step\nTC One,Launch App\n"
    )
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step\nLaunch App,Launch App,\n"
    )
    (tmp_path / "config.yaml").write_text(config_text)


_ALL_DISABLED_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""


class TestNoEnabledDriverGate:

    def test_driver_free_suite_runs_without_a_driver(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text(
            "test_case,test_step\nTC One,Compute Total\n"
        )
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\n"
            "Compute Total,Evaluate,total,1 + 1\n"
        )
        assert execute_module.run_project(str(tmp_path), use_printer=False) is True


_APPIUM_CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: http://127.0.0.1:1
      capabilities:
        platformName: Android
elements_sources:
  - appium_find_element:
      enabled: true
      capabilities: {}
"""
_RULE = {"name": "Rate Us", "detect": {"text_contains": ["rate us"]}, "action": {"type": "tap", "target": "Later"}}
_SWIPE = {**_RULE, "action": {"type": "swipe", "target": "Later"}}


class TestInvalidPopupSettingsStopTheRunBeforeAnySession:

    @pytest.mark.parametrize("config, rules_file, expected", [
        ({"popup_rules": [_SWIPE]}, None, ["popup_rules['Rate Us'].action.type", "'swipe'"]),
        ({"popup_rules": [{k: v for k, v in _RULE.items() if k != "detect"}]}, None,
         ["popup_rules['Rate Us'].detect", "Field required"]),
        ({"popup_rules": [{**_RULE, "check": "sometimes"}]}, None, ["popup_rules['Rate Us'].check", "'sometimes'"]),
        ({"permissions": {"camera": "yes_please"}}, None, ["permissions.camera", "'yes_please'"]),
        ({"permissions": {"telepathy": "allow"}}, None, ["Unknown permission 'telepathy'"]),
        ({}, [_SWIPE], ["popup_rules.json", "popup_rules['Rate Us'].action.type", "'swipe'"]),
    ], ids=["unknown action", "missing detect", "wrong check", "permission value", "permission name", "rules file"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_the_error_names_the_bad_field_and_value(self, tmp_path, monkeypatch, capsys, entry, config, rules_file, expected):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _APPIUM_CONFIG + (yaml.safe_dump(config) if config else ""))
        if rules_file is not None:
            (tmp_path / "popup_rules.json").write_text(json.dumps(rules_file))
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in shown
        for text in expected:
            assert text in shown



class _ApiServer(BaseHTTPRequestHandler):
    """Answers /status/<code> with that status and records every request it gets."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.path, self.headers.get("Authorization"), json.loads(body or b"null")))
        self.send_response(int(self.path.rsplit("/", 1)[-1]))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"order": {"id": "A-1"}}')

    def log_message(self, *args):
        pass


@pytest.fixture
def api_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ApiServer)
    server.requests = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()


_ORDER_API = """\
api:
  global_defaults: {retries: 0}
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:{port}
      global_headers: {content-type: application/json}
      apis:
        order:
          name: Create order
          description: Creates an order
          endpoint: /status/{status}
          request:
            method: POST
            timeout: 5
            headers: {Authorization: "Bearer ${token}", X-Trace: "any-header-name"}
            body: {sku: "${sku}", lines: [{qty: 2}]}
          expected_result:
            expected_status: {expected}
            json_schema: {type: object}
            jsonpath_assertions:
              - {path: $.order.id, condition: "len($) > 0"}
            extract: {order_id: $.order.id, order_ref: order.id}
Elements:
  unused: x
"""

def _api_project(tmp_path, api_yaml: str) -> str:
    _make_project(tmp_path, _ALL_DISABLED_CONFIG)
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nTC Order,Order\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nOrder,Invoke API,shop.order,\n"
    )
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\ntoken,t0k\nsku,SKU-9\n")
    (tmp_path / "api.yaml").write_text(api_yaml)
    return str(tmp_path)


def _order_api(server, status: int, expected: int, edit: tuple[str, str] = ("", "")) -> str:
    text = _ORDER_API.replace("{port}", str(server.server_port))
    text = text.replace("{status}", str(status)).replace("{expected}", str(expected))
    return text.replace(*edit) if edit[0] else text


class TestApiFile:

    @pytest.mark.parametrize("status, expected, passes", [
        (200, 200, True),
        (500, 500, True),
        (500, 200, False),
    ], ids=["200 as expected", "500 as expected", "500 when 200 is expected"])
    def test_a_valid_file_with_every_field_runs_and_checks_the_status(self, tmp_path, api_server, status, expected, passes):
        folder = _api_project(tmp_path, _order_api(api_server, status, expected))
        assert execute_module.run_project(folder, use_printer=False) is passes
        assert api_server.requests == [(f"/status/{status}", "Bearer t0k", {"sku": "SKU-9", "lines": [{"qty": 2}]})]

    @pytest.mark.parametrize("edit, expected", [
        (("expected_result:", "expected_results:"), ["api.collections.shop.apis.order.expected_results", "Extra inputs"]),
        (("expected_status:", "expected_staus:"), ["expected_result.expected_staus", "Extra inputs"]),
        (("jsonpath_assertions:", "jsonpath_assertion:"), ["expected_result.jsonpath_assertion", "Extra inputs"]),
        (("condition:", "conditon:"), ["jsonpath_assertions.0.condition: Field required", "jsonpath_assertions.0.conditon"]),
        (("{path: $.order.id, ", "{"), ["jsonpath_assertions.0.path: Field required"]),
        (("path: $.order.id", 'path: "$.order["'), ["jsonpath_assertions.0.path: not a valid JSONPath"]),
        (('condition: "len($) > 0"', 'condition: " "'), ["jsonpath_assertions.0.condition: must not be blank"]),
        (("headers: {Auth", "header: {Auth"), ["apis.order.request.header", "Extra inputs"]),
        (("timeout: 5", "timeout: soon"), ["request.timeout", "valid integer"]),
        (("global_headers:", "global_header:"), ["api.collections.shop.global_header", "Extra inputs"]),
        (("      base_url:", "      url:"), ["api.collections.shop.base_url: Field required", "api.collections.shop.url"]),
        (("api:\n", "apis:\n"), ["the top-level key is 'api', not 'apis'"]),
        (("api:\n", "API:\n"), ["the top-level key is 'api', not 'API'"]),
        (("api:\n", "API: {}\napi:\n"), ["the top-level key is 'api', not 'API'"]),
        (("order_id: $.order.id", 'order_id: "$.order["'), ["expected_result.extract.order_id: not a valid JSONPath"]),
        (("Elements:\n", "expected_result: {expected_status: 200}\nElements:\n"),
         ["'expected_result' is not a section of the file; API fields go under 'api'"]),
        (("Elements:\n", "elements:\n"), ["'elements' is not a section of the file", "'Test Cases', 'Modules' and 'Elements'"]),
        (("Elements:\n", "test_cases:\n"), ["'test_cases' is not a section of the file"]),
    ], ids=["expected_result", "expected_status", "jsonpath_assertions", "condition", "no path", "bad path",
            "blank condition", "request headers", "timeout type", "global_headers", "base_url", "top-level key",
            "top-level key case", "top-level key beside api", "bad extract path", "check beside api",
            "section in another case", "section in another spelling"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_a_field_it_cannot_use_stops_the_run_before_any_request(
        self, tmp_path, api_server, monkeypatch, capsys, entry, edit, expected
    ):
        monkeypatch.setenv("COLUMNS", "400")
        folder = _api_project(tmp_path, _order_api(api_server, 500, 200, edit))
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0503" in shown
        assert "api.yaml: " in shown
        for text in expected:
            assert text in shown
        assert api_server.requests == []

    @pytest.mark.parametrize("edit, field", [
        (("timeout: 5", "Authorizaton: Bearer s3cr3t-T0KEN"), "request.Authorizaton"),
        (("timeout: 5", "timeout: s3cr3t-T0KEN"), "request.timeout"),
        (("{path: $.order.id, ", "{name: s3cr3t-T0KEN, path: $.order.id, "), "jsonpath_assertions.0.name"),
        (("path: $.order.id", "path: $.order s3cr3t-T0KEN"), "jsonpath_assertions.0.path"),
        (("order_id: $.order.id", 'order_id: "$.order[s3cr3t-T0KEN"'), "extract.order_id"),
    ], ids=["misspelled header", "value of the wrong type", "named assertion", "token in a JSONPath",
            "token in an extract path"])
    def test_the_error_names_the_field_but_not_its_value(self, tmp_path, api_server, monkeypatch, capsys, edit, field):
        monkeypatch.setenv("COLUMNS", "400")
        folder = _api_project(tmp_path, _order_api(api_server, 200, 200, edit))
        with pytest.raises(SystemExit):
            execute_module.run_project(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert field in shown
        assert "s3cr3t" not in shown

def _config_for(driver: str, **dep_kwargs) -> Config:
    return Config(driver_sources=[{driver: DependencyConfig(enabled=True, **dep_kwargs)}])


class TestProbeTcp:

    @pytest.mark.parametrize("url", [None, "", "   ", "http://:4723/wd/hub"])
    def test_missing_or_unparseable_url_returns_false(self, url):
        assert execute_module._probe_tcp(url, default_port=4723) is False


def _fake_adb_run(stdout):
    def _run(*args, **kwargs):
        return SimpleNamespace(stdout=stdout)
    return _run


class TestAdbDeviceCount:

    def test_ignores_offline_entries(self):
        stdout = "List of devices attached\nemulator-5554\toffline\n"
        with patch.object(execute_module.shutil, "which", return_value="/usr/bin/adb"), \
                patch.object(execute_module.subprocess, "run", _fake_adb_run(stdout)):
            assert execute_module._adb_device_count() == 0


class TestPreflightGate:
    def test_appium_unreachable_names_the_fix(self):
        config = _config_for("appium", url="http://127.0.0.1:9999")
        with patch.object(execute_module, "_probe_tcp", return_value=False):
            problem = execute_module._preflight(config, folder_path="/proj")
        assert problem.reason == "E0102: No Appium server reachable at http://127.0.0.1:9999."
        assert "Start one in another terminal:  appium" in problem.lines
        assert "Then re-run:  optics execute /proj" in problem.lines

    def test_android_without_devices_is_a_problem(self):
        config = _config_for("appium", capabilities={"platformName": "Android"})
        with patch.object(execute_module, "_probe_tcp", return_value=True), \
                patch.object(execute_module, "_adb_device_count", return_value=0):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: No Android device/emulator attached (adb reports none)."
        assert "then check:  adb devices" in problem.lines

    def test_android_without_adb_is_a_problem(self):
        config = _config_for("appium", capabilities={"platformName": "android"})
        with patch.object(execute_module, "_probe_tcp", return_value=True), \
                patch.object(execute_module, "_adb_device_count", return_value=None):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: Android run requested, but the adb tool was not found."
        assert any("platform-tools" in line for line in problem.lines)

    def test_selenium_unreachable_names_the_server(self):
        config = _config_for("selenium", url="http://localhost:4444/wd/hub")
        with patch.object(execute_module, "_probe_tcp", return_value=False):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: No Selenium/WebDriver server reachable at http://localhost:4444/wd/hub."
