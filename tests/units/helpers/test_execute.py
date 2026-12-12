from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
import signal

import pytest
import yaml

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


class TestYamlSectionKeys:
    """A YAML file's sections are read under every key that sorts the file, so no test case is dropped."""

    @pytest.mark.parametrize("test_cases, modules, elements, written_as", [
        ("Test Cases", "Modules", "Elements", "mapping"),
        ("test_cases", "modules", "elements", "mapping"),
        ("TEST-CASES", "MODULES", "ELEMENTS", "mapping"),
        ("testcases", "Modules", "Elements", "list"),
    ], ids=["title case", "snake case", "upper with dash", "list form"])
    def test_every_yaml_test_case_runs_beside_the_csv_ones(self, tmp_path, test_cases, modules, elements, written_as):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCSV Test,Add One\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        sections = {
            test_cases: {"YAML Test": ["Add One"]},
            modules: {"Add One": ['Evaluate ${total} "${start} + 1"']},
            elements: {"start": "1"},
        }
        if written_as == "list":
            sections = {key: [{name: value} for name, value in entries.items()] for key, entries in sections.items()}
        (tmp_path / "suite.yaml").write_text(yaml.safe_dump(sections, sort_keys=False))

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        assert 'name="CSV Test"' in report
        assert 'name="YAML Test"' in report

    def test_a_section_under_two_keys_is_read_whole_and_a_repeated_name_keeps_the_later_one(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        sections = {
            "Test Cases": {"First": ["Passes"], "Twice": ["Fails"]},
            "test_cases": {"Second": ["Passes"], "Twice": ["Passes"]},
            "Modules": {"Passes": ['Evaluate ${total} "1 + 1"'], "Fails": ['Evaluate ${total} "1 +"']},
        }
        (tmp_path / "suite.yaml").write_text(yaml.safe_dump(sections, sort_keys=False))

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        for name in ("First", "Second", "Twice"):
            assert report.count(f'<testcase name="{name}"') == 1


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
        ({"permissions": {"telepathy": "allow"}}, None, ["Unknown permission 'telepathy'"]),
        ({}, [_SWIPE], ["popup_rules.json", "popup_rules['Rate Us'].action.type", "'swipe'"]),
    ], ids=["unknown action", "permission name", "rules file"])
    def test_the_error_names_the_bad_field_and_value(self, tmp_path, monkeypatch, capsys, config, rules_file, expected):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _APPIUM_CONFIG + (yaml.safe_dump(config) if config else ""))
        if rules_file is not None:
            (tmp_path / "popup_rules.json").write_text(json.dumps(rules_file))
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            execute_module.run_project(folder, use_printer=False)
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


@pytest.mark.parametrize("stop", [name for name in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, name)])
def test_a_stopped_run_gives_its_caller_back_the_stop_handlers_it_had(stop):
    """An in-process caller of a run that was stopped keeps its own handlers for Ctrl-C, SIGTERM and Ctrl-Break: a
    pytest session or an SDK script must still be stoppable after it."""
    def caller(_signum, _frame):
        """The caller's own handler; the run's stop must not leave it replaced."""

    stops = execute_module._STOP_SIGNALS
    before = {each: signal.signal(each, caller) for each in stops}

    async def stopped_run():
        signal.raise_signal(getattr(signal, stop))
        # Nothing sets this event: the run waits until its stop ends it.
        await asyncio.Event().wait()

    run = stopped_run()
    try:
        with pytest.raises((KeyboardInterrupt, SystemExit)):
            execute_module.run_until_stopped(run)
        after = [signal.getsignal(each) for each in stops]
    finally:
        for each, earlier in before.items():
            signal.signal(each, earlier)
    assert after == [caller] * len(stops)


def test_misspelled_devices_block_stops_run_and_ignores_unrelated_yaml_files(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "config.yaml").write_text(
        "driver_sources:\n  - playwright: {enabled: true}\n"
        "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
        "devices:\n"
        "  PH1:\n    driver_source:\n      - playwright: {enabled: true}\n"
    )
    (bad / "test_cases.csv").write_text("test_case,test_step,device\nT,M,PH1\n")
    (bad / "modules.csv").write_text("module_name,module_step\nM,Close And Terminate App\n")
    bad_dir = str(bad)
    with pytest.raises(SystemExit) as exited:
        execute_module.run_project(bad_dir, use_printer=False)
    assert exited.value.code != 0

    # A valid single-device project with a backup config or unrelated YAML file holding a devices map still runs.
    good = tmp_path / "good"
    (good / "execution_output").mkdir(parents=True)
    (good / "data").mkdir(parents=True)
    (good / "config.yaml").write_text(
        "save_captures: false\n"
        "driver_sources:\n  - playwright: {enabled: true}\n"
        "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
    )
    (good / "execution_output" / "backup.yaml").write_text(
        "devices:\n  PH1:\n    driver_sources:\n      - playwright: {enabled: true}\n"
    )
    (good / "data" / "inventory.yaml").write_text("devices:\n  PH1:\n    owner: qa\n")
    (good / "test_cases.csv").write_text("test_case,test_step,device\nT,M,PH1\n")
    (good / "modules.csv").write_text("module_name,module_step,param_1\nM,Sleep,0\n")
    assert execute_module.run_project(str(good), use_printer=False) is True


class TestWhichFilesAreRead:
    @pytest.mark.parametrize("skipped", [".venv", "venv"])
    def test_skipped_folders_inside_project_are_ignored_across_walkers(self, tmp_path, skipped):
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module
        from optics_framework.helper import project_edit
        from optics_framework.optics import Optics

        cfg = (
            "driver_sources:\n  - appium:\n      enabled: true\n      url: {url}\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: true\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Launch App\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "config.yaml").write_text(cfg.format(url="http://own:4723"))
        (tmp_path / "popup_rules.json").write_text("[]")
        (tmp_path / "icon.png").write_bytes(b"")

        hidden = tmp_path / skipped / "lib" / "site-packages" / "optics_framework" / "samples" / "gmail"
        hidden.mkdir(parents=True)
        (hidden / "test_cases.csv").write_text("test_case,test_step\nGmail,Open\n")
        (hidden / "modules.csv").write_text("module_name,module_step\nOpen,Launch App\n")
        (hidden / "elements.csv").write_text("element_name,element_id\nbtn,sample\n")
        (hidden / "config.yaml").write_text(cfg.format(url="http://sample:4723"))
        (hidden / "popup_rules.json").write_text("[]")
        (hidden / "logo.png").write_bytes(b"")

        tests, modules, elements, _api, _errors, config = execute_module.find_files(str(tmp_path))
        assert [p.split("/")[-1].split("\\")[-1] for p in tests + modules + elements] == [
            "test_cases.csv", "modules.csv", "elements.csv"
        ]
        assert config.driver_sources[0]["appium"].url == "http://own:4723"
        assert list(execute_module.discover_templates(str(tmp_path)).templates) == ["icon.png"]
        assert list(Optics().discover_templates(str(tmp_path)).templates) == ["icon.png"]
        assert execute_module.find_popup_rules(str(tmp_path)) == [str(tmp_path / "popup_rules.json")]
        gen_files = generate_module.find_all_files(str(tmp_path))
        assert all(skipped not in str(v) for v in gen_files.values() if v)
        live_cfg = live_module._load_partial_config(str(tmp_path))
        assert live_cfg.driver_sources[0]["appium"].url == "http://own:4723"
        edited = project_edit.read_project({
            "test_cases.csv": "test_case,test_step\nTC,Mod\n",
            "modules.csv": "module_name,module_step\nMod,Launch App\n",
            f"{skipped}/modules.csv": "module_name,module_step\nOld,Launch App\n",
        })
        assert "Old" not in edited.modules
