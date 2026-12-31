"""Browser isolation through the project runners and their real Chrome drivers."""

import csv
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Thread
from xml.etree import ElementTree  # nosec B405

import pytest

from optics_framework.common.error import OpticsError
from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box


@pytest.fixture
def checkout():
    handler = partial(SimpleHTTPRequestHandler, directory=Path(__file__).parent / "web_fixture")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/isolation_checkout.html"
        finally:
            server.shutdown()
            thread.join()


def _write_csv(path, headers, rows):
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)


def _project(path, driver, capabilities, cases, modules, server=None):
    config = {
        "case_isolation": True,
        "save_captures": False,
        "halt_duration": 0,
        "driver_sources": [{driver: {"enabled": True, "url": server, "capabilities": capabilities}}],
        "elements_sources": [{f"{driver}_find_element": {"enabled": True}}],
    }
    # JSON is valid YAML and avoids hand-quoting capabilities.
    (path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    _write_csv(path / "cases.csv", ("test_case", "test_step"), cases)
    _write_csv(path / "modules.csv", ("module_name", "module_step", "param_1", "param_2"), modules)


def _run_and_fail(path, runner):
    project = str(path)
    if runner == "pytest":
        with pytest.raises(OpticsError, match="Pytest execution failed"):
            run_project(project, runner=runner, use_printer=False)
    else:
        assert run_project(project, runner=runner, use_printer=False) is False


def _cases(path):
    return {case.get("name"): case for case in
            ElementTree.parse(path / "execution_output" / "junit_output.xml").iter("testcase")}  # nosec B314


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
@pytest.mark.parametrize("driver", ["playwright", "playwright-cdp", "selenium"])
def test_case_browser_is_fresh_and_hooks_share_it(tmp_path, request, checkout, runner, driver):
    if driver == "playwright-cdp":
        server = request.getfixturevalue("remote_headless_chromium")
        driver = "playwright"
    elif driver == "playwright":
        api = pytest.importorskip("playwright.sync_api")
        with api.sync_playwright() as pw:
            try:
                pw.chromium.launch(channel="chrome", headless=True).close()
            except api.Error as error:
                if os.environ.get("CI"):
                    raise
                pytest.skip(f"Chrome channel unavailable: {error}")
        server = None
    if driver == "playwright":
        origin = checkout.rsplit("/", 1)[0]
        capabilities = {
            "channel": "chrome", "headless": True,
            "storage_state": {"cookies": [], "origins": [{"origin": origin, "localStorage": [
                {"name": "login", "value": "demo-seed"},
            ]}]},
        }
        seed_check = [
            ("Open", "Execute Script", "return localStorage.getItem('login')", "store_as=login"),
            ("Open", "Assert Equality", "${login}", "demo-seed"),
        ]
    else:
        server = request.getfixturevalue("server_url")  # NOSONAR only the selenium rows start a WebDriver server
        capabilities = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}
        seed_check = []
    _project(tmp_path, driver, capabilities, [
        ("Suite Setup", "Open"),
        ("Suite Setup", "Suite State"),
        ("Test Setup", "Open"),
        ("Place order", "Place"),
        ("Broken checkout", "Break"),
        ("Test Teardown", "Check"),
        ("Suite Teardown", "Open"),
    ], [
        ("Open", "Launch App", checkout),
        *seed_check,
        ("Open", "Get Window Titles", "store_as=titles"),
        ("Open", "Assert Equality", "${titles}", '["Optics Demo Store | Checkout"]'),
        ("Suite State", "Execute Script", "document.cookie = 'suite=old'; localStorage.setItem('suite', 'old')"),
        ("Place", "Press Element", "css=#checkout"),
        ("Place", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        ("Place", "Execute Script", "document.cookie = 'draft=old'; sessionStorage.setItem('draft', 'old'); localStorage.setItem('login', 'changed')"),
        ("Place", "Launch Other App", checkout),
        ("Break", "Launch App", checkout + "?broken=1"),
        ("Break", "Press Element", "css=#checkout"),
        ("Break", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        ("Check", "Assert Presence", "css=#checkout", "0"),
        ("Check", "Execute Script", """
            return !location.search || (document.querySelector('#error').hidden === false &&
                   !document.cookie && !sessionStorage.getItem('draft') && !localStorage.getItem('suite'))
         """, "store_as=clean"),
        ("Check", "Assert Equality", "${clean}", "True"),
    ], server)

    _run_and_fail(tmp_path, runner)
    cases = _cases(tmp_path)
    assert {name: case.get("status") for name, case in cases.items()} == {
        "Suite Setup": "PASS",
        "Test Setup (Place order)": "PASS",
        "Place order": "PASS",
        "Test Teardown (Place order)": "PASS",
        "Test Setup (Broken checkout)": "PASS",
        "Broken checkout": "FAIL",
        "Test Teardown (Broken checkout)": "PASS",
        "Suite Teardown": "PASS",
    }
    assert "receipt" in cases["Broken checkout"].find("failure").get("message", "")


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_case_startup_failure_cannot_run_hooks_on_an_old_browser(tmp_path, monkeypatch, server_url, checkout, runner):
    from selenium import webdriver
    from selenium.common.exceptions import SessionNotCreatedException

    remote = webdriver.Remote
    launches = 0

    def fail_second_launch(*args, **kwargs):
        nonlocal launches
        launches += 1
        if launches == 2:
            raise SessionNotCreatedException("demo startup failure")
        return remote(*args, **kwargs)

    monkeypatch.setattr(webdriver, "Remote", fail_second_launch)
    _project(tmp_path, "selenium", {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}, [
        ("Test Setup", "Open"), ("First", "Verify"), ("Second", "Verify"), ("Third", "Verify"),
        ("Test Teardown", "Verify"),
    ], [
        ("Open", "Launch App", checkout),
        ("Verify", "Assert Presence", "css=#checkout", "0"),
    ], server_url)

    _run_and_fail(tmp_path, runner)
    cases = _cases(tmp_path)
    assert {name: case.get("status") for name, case in cases.items()} == {
        "Test Setup (First)": "PASS", "First": "PASS", "Test Teardown (First)": "PASS",
        "Test Setup (Second)": "ERROR", "Second": "NOT_RUN", "Test Teardown (Second)": "NOT_RUN",
        "Test Setup (Third)": "PASS", "Third": "PASS", "Test Teardown (Third)": "PASS",
    }
    assert "demo startup failure" in cases["Test Setup (Second)"].find("error").get("message", "")


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_unavailable_browser_only_fails_the_case_that_uses_it(tmp_path, server_url, checkout, runner):
    # The checkout HTTP server rejects WebDriver's session request for Backup.
    unavailable = checkout.rsplit("/", 1)[0]
    config = {
        "case_isolation": True,
        "save_captures": False,
        "halt_duration": 0,
        "elements_sources": [{"selenium_find_element": {"enabled": True}}],
        "devices": {
            name: {"driver_sources": [{"selenium": {
                "enabled": True,
                "url": endpoint,
                "capabilities": {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}},
            }}]}
            for name, endpoint in [("Primary", server_url), ("Backup", unavailable), ("Hooks", server_url)]
        },
    }
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    _write_csv(tmp_path / "cases.csv", ("test_case", "test_step", "device"), [
        ("Test Setup", "Open hook", "Hooks"),
        ("Write receipt", "Write", "Primary"),
        ("Use backup", "Check", "Backup"),
        ("Check fresh browser", "Check", "Primary"),
        ("Test Teardown", "Verify hook", "Hooks"),
    ])
    _write_csv(tmp_path / "modules.csv", ("module_name", "module_step", "param_1", "param_2"), [
        ("Write", "Launch App", checkout),
        ("Write", "Press Element", "css=#checkout"),
        ("Write", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        ("Check", "Launch App", checkout),
        ("Check", "Assert Presence", "css=#empty:not([hidden])", "0"),
        ("Open hook", "Launch App", checkout),
        ("Open hook", "Press Element", "css=#checkout"),
        ("Verify hook", "Assert Presence", "css=#receipt:not([hidden])", "0"),
    ])

    _run_and_fail(tmp_path, runner)
    cases = _cases(tmp_path)
    assert {name: case.get("status") for name, case in cases.items()} == {
        "Test Setup (Write receipt)": "PASS",
        "Write receipt": "PASS",
        "Test Teardown (Write receipt)": "PASS",
        "Test Setup (Use backup)": "ERROR",
        "Use backup": "NOT_RUN",
        "Test Teardown (Use backup)": "NOT_RUN",
        "Test Setup (Check fresh browser)": "PASS",
        "Check fresh browser": "PASS",
        "Test Teardown (Check fresh browser)": "PASS",
    }
    error = cases["Test Setup (Use backup)"].find("error")
    assert error.get("device") == "Backup"
    assert "on device Backup" in error.get("message", "")


def test_isolation_refuses_to_replace_an_existing_remote_context(tmp_path, remote_headless_chromium, checkout):
    _project(tmp_path, "playwright", {"context": "existing"}, [("Checkout", "Open")],
             [("Open", "Launch App", checkout)], remote_headless_chromium)

    _run_and_fail(tmp_path, "test_runner")

    assert _cases(tmp_path)["Checkout"].get("status") == "ERROR"
    assert "context: existing" in (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
