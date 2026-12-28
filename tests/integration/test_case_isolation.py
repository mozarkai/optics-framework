"""Browser isolation through the project runners and their real Chrome drivers."""

import asyncio
import csv
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import stat
from pathlib import Path
import urllib.request
from threading import Thread
from xml.etree import ElementTree  # nosec B405

import pytest

from optics_framework.common.error import OpticsError
from optics_framework.helper.execute import run_project
from tests.integration.conftest import WEBDRIVER_BROWSERS, _webdriver_server

pytestmark = pytest.mark.black_box


@pytest.fixture(scope="module")
def edge_server(tmp_path_factory):
    """msedgedriver and Edge's capabilities, once Edge has started there; a skip where Selenium, Edge or msedgedriver is missing.

    An Edge that Selenium Manager downloaded is named, since msedgedriver looks only where Edge installs."""
    selenium_manager = pytest.importorskip("selenium.webdriver.common.selenium_manager")
    try:
        found = selenium_manager.SeleniumManager().binary_paths(["--browser", "edge", "--offline"])
    except Exception as e:
        pytest.skip(f"Selenium Manager --offline found no Edge or msedgedriver: {e}")
    if not found.get("driver_path"):
        pytest.skip("Selenium Manager --offline found no msedgedriver")
    options = {**WEBDRIVER_BROWSERS["edge"]["ms:edgeOptions"], **({"binary": found["browser_path"]} if found.get("browser_path") else {})}
    if _sandbox_helper_is_broken(found.get("browser_path")):
        options["args"] = [*options["args"], "--no-sandbox"]  # the cases open this repository's own pages only
    _edge_starts(found["driver_path"], options, tmp_path_factory.mktemp("edge") / "msedgedriver.log")
    with _webdriver_server("edge") as url:
        yield url, {**WEBDRIVER_BROWSERS["edge"], "ms:edgeOptions": options}


def _sandbox_helper_is_broken(browser):
    """Whether Edge on Linux has a sandbox helper that is not set-uid root: Edge then exits at once instead of running without it.

    GitHub's Ubuntu images are like that: they run ``chmod -R 777 /opt`` after the install."""
    helper = Path(browser).with_name("msedge-sandbox") if browser else None
    if helper is None or not helper.exists():
        return False
    found = helper.stat()
    return found.st_uid != 0 or not found.st_mode & stat.S_ISUID


def _edge_starts(driver_path, options, log):
    """Fail once with msedgedriver's own log when Edge does not start, so the reason is not lost in every case's error."""
    from selenium import webdriver
    from selenium.webdriver.edge.service import Service
    edge = webdriver.EdgeOptions()
    for argument in options["args"]:
        edge.add_argument(argument)
    if "binary" in options:
        edge.binary_location = options["binary"]
    try:
        webdriver.Edge(options=edge, service=Service(driver_path, service_args=["--verbose"], log_output=str(log))).quit()
    except Exception as e:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:] if log.exists() else []
        pytest.fail(f"Edge did not start: {e}\n--- the last lines of msedgedriver's log ---\n" + "\n".join(tail))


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
@pytest.mark.parametrize("driver", ["playwright", "selenium", "edge"])
def test_case_browser_is_fresh_and_hooks_share_it(tmp_path, request, checkout, runner, driver):
    if driver == "playwright":
        api = pytest.importorskip("playwright.sync_api")
        with api.sync_playwright() as pw:
            try:
                pw.chromium.launch(channel="chrome", headless=True).close()
            except api.Error as error:
                if os.environ.get("CI"):
                    raise
                pytest.skip(f"Chrome channel unavailable: {error}")
        origin = checkout.rsplit("/", 1)[0]
        capabilities = {
            "channel": "chrome", "headless": True,
            "storage_state": {"cookies": [], "origins": [{"origin": origin, "localStorage": [
                {"name": "login", "value": "demo-seed"},
            ]}]},
        }
        server = None
        seed_check = [
            ("Open", "Execute Script", "return localStorage.getItem('login')", "store_as=login"),
            ("Open", "Assert Equality", "${login}", "demo-seed"),
        ]
    elif driver == "edge":
        server, capabilities = request.getfixturevalue("edge_server")  # NOSONAR only the edge rows start msedgedriver
        driver, seed_check = "selenium", []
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


CHROMIUM = {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
            "elements_sources": [{"playwright_find_element": {"enabled": True}}]}
TWO_BROWSERS = {"elements_sources": CHROMIUM["elements_sources"],
                "devices": {device: {"driver_sources": CHROMIUM["driver_sources"]} for device in ("PH1", "PH2")}}
# An order stores its receipt in the browser; the last step reads it back after the fresh start.
ORDER_THEN_FRESH = [("Launch App", "{url}"), ("Press Element", "css=#checkout"), ("Assert Presence", "css=#receipt:not([hidden])", "0"),
                    ("Start Fresh Session",), ("Launch App", "{url}"),
                    ("Execute Script", "return 'receipt: ' + localStorage.getItem('demo-receipt')")]


def _sdk_steps(checkout, _tmp_path, config, device):
    from optics_framework.optics import Optics
    optics = Optics(config)
    try:
        return [getattr(optics.device(device) if device else optics, keyword.lower().replace(" ", "_"))(*(arg.format(url=checkout) for arg in args))
                for keyword, *args in ORDER_THEN_FRESH][-1]
    finally:
        optics.quit()


def _live_steps(checkout, tmp_path, config, _device):  # live starts on the first device
    from optics_framework.helper.live import ActionStatus, LiveController
    (tmp_path / "config.yaml").write_text(json.dumps({**config, "save_captures": False}), encoding="utf-8")
    live = LiveController(str(tmp_path))
    try:
        ran = [live.run_keyword(" ".join([keyword.lower().replace(" ", "_"), *(json.dumps(arg.format(url=checkout)) for arg in args)]))
               for keyword, *args in ORDER_THEN_FRESH]
    finally:
        live.teardown()
    return ran[-1].value if all(step.status is ActionStatus.PASS for step in ran) else [step.message for step in ran]


def _serve_steps(checkout, _tmp_path, config, device):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json=config)
        assert started.status_code == 200, started.text
        whole = started.json()["session_id"]
        session_id = started.json()["devices"][device]["session_id"] if device else whole
        try:
            replies = [client.post(f"/v1/sessions/{session_id}/action", json={
                "mode": "keyword", "keyword": keyword, "params": [arg.format(url=checkout) for arg in args]}).json()
                for keyword, *args in ORDER_THEN_FRESH]
        finally:
            client.delete(f"/v1/sessions/{whole}/stop")
    return (replies[-1].get("data") or {}).get("result", replies)


def _mcp_steps(checkout, _tmp_path, config, device):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server
    names = {"Launch App": ["app_identifier"], "Press Element": ["element"], "Assert Presence": ["element", "timeout"],
             "Start Fresh Session": [], "Execute Script": ["script_or_json"]}

    async def run():
        async with fastmcp.Client(build_server()) as client:
            browser = {"driver": "playwright", "capabilities": {"headless": True}}
            started = await client.call_tool("start_session", {"devices": dict.fromkeys(config["devices"], browser)} if device else browser)
            ids = re.findall(r"^session (\S+)" + (rf" \({device}" if device else ""), started.content[0].text, re.M)
            try:
                return [(await client.call_tool("run_keyword", {
                    "session_id": ids[0], "keyword": keyword.lower().replace(" ", "_"),
                    "params": dict(zip(names[keyword], (arg.format(url=checkout) for arg in args)))}, raise_on_error=False)).content[0].text
                    for keyword, *args in ORDER_THEN_FRESH]
            finally:
                await asyncio.to_thread(expose_api.session_manager.terminate_all)
    replies = asyncio.run(run())
    return replies[-1].rpartition("result: ")[2].splitlines()[0] if not any("FAIL" in reply for reply in replies) else replies


@pytest.mark.parametrize(("config", "device"), [(CHROMIUM, None), (TWO_BROWSERS, "PH1")], ids=["one browser", "a named device"])
@pytest.mark.parametrize("steps", [_sdk_steps, _live_steps, _serve_steps, _mcp_steps], ids=["sdk", "live", "serve", "mcp"])
def test_each_front_end_starts_a_fresh_browser_when_asked(tmp_path, monkeypatch, chromium, checkout, steps, config, device):
    from optics_framework.common import expose_api
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    seen = []
    # On a thread: a keyword that waits for the lock its own step holds on the device never returns.
    run = Thread(target=lambda: seen.append(steps(checkout, tmp_path, config, device)), daemon=True)
    run.start()
    run.join(timeout=90)
    assert seen == ["receipt: null"]


def _kept_profile(browser, profile):
    """A WebDriver browser that opens ``profile``, a folder the run keeps, as a signed-in user's browser does."""
    key = next(key for key in WEBDRIVER_BROWSERS[browser] if key.endswith("Options"))
    options = WEBDRIVER_BROWSERS[browser][key]
    return {**WEBDRIVER_BROWSERS[browser], key: {**options, "args": [*options["args"], f"--user-data-dir={profile}"]}}


@pytest.mark.parametrize(("driver", "code"), [("playwright", "E0501"), ("selenium", "E0501"), ("edge", "E0501"), ("appium", "E0105")])
def test_a_session_that_is_not_optics_own_refuses_a_fresh_start_and_keeps_its_state(tmp_path, request, chromium, checkout, driver, code):
    from optics_framework.optics import Optics
    profile = tmp_path / "profile"
    entry = {
        "playwright": lambda: {"capabilities": {"headless": True, "user_data_dir": str(profile)}},
        "selenium": lambda: {"url": request.getfixturevalue("server_url"), "capabilities": _kept_profile("chrome", profile)},
        "edge": lambda: (lambda server: {"url": server[0], "capabilities": {
            **server[1], "ms:edgeOptions": {**server[1]["ms:edgeOptions"], "args": [*server[1]["ms:edgeOptions"]["args"], f"--user-data-dir={profile}"]}}})(
            request.getfixturevalue("edge_server")),
        "appium": lambda: {"url": "http://127.0.0.1:9", "capabilities": {"platformName": "Android", "appium:appPackage": "com.example.shop"}},
    }[driver]()
    name = "selenium" if driver == "edge" else driver
    optics = Optics({"driver_sources": [{name: {"enabled": True, **entry}}], "elements_sources": [{f"{name}_find_element": {"enabled": True}}]})
    try:
        if driver != "appium":
            optics.launch_app(checkout)
            optics.press_element("css=#checkout")
        with pytest.raises(OpticsError) as refused:
            optics.start_fresh_session()
        if driver != "appium":
            optics.assert_presence("css=#receipt:not([hidden])", "0")
    finally:
        optics.quit()
    assert refused.value.code.value == code


def test_serve_refuses_case_isolation_that_it_cannot_apply(monkeypatch):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={**CHROMIUM, "case_isolation": True})
    assert (started.status_code, started.json()["detail"]["code"]) == (400, "E0501"), started.text
    assert "Start Fresh Session" in started.json()["detail"]["hint"]


def _run_generated(path, cli, framework):
    """Generate the project's suite, run it, and return each test's pass by name and the report's text."""
    import importlib.util
    import subprocess  # nosec B404
    import sys
    if importlib.util.find_spec(framework) is None:
        pytest.skip(f"{framework} is not installed")
    (path / "elements.csv").write_text("Element_Name,Element_ID\nunused,css=#unused\n", encoding="utf-8")
    assert cli("generate", str(path), "--framework", framework).returncode == 0
    written = next((path / "generated" / "Tests").glob("test_*.*"))
    command = ([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-cov", "--junitxml=report.xml", written.name]
               if framework == "pytest" else [sys.executable, "-m", "robot", "--xunit", "report.xml", "--output", "NONE",
                                              "--log", "NONE", "--report", "NONE", written.name])
    subprocess.run(command, cwd=written.parent, capture_output=True, text=True, timeout=300,  # nosec B603
                   env={**os.environ, "OPTICS_NO_UPDATE_CHECK": "1"})
    passed: dict[str, bool] = {}
    # pytest writes a test whose step and teardown both fail as two entries of one name.
    for case in ElementTree.parse(written.parent / "report.xml").iter("testcase"):  # nosec B314
        name = case.get("name").removeprefix("test_").replace("_", " ").casefold()
        passed[name] = passed.get(name, True) and not any(child.tag in ("failure", "error") for child in case)
    return passed, (written.parent / "report.xml").read_text(encoding="utf-8")


@pytest.mark.parametrize("framework", ["pytest", "robot"])
def test_a_generated_suite_starts_each_case_fresh_with_its_hooks(tmp_path, cli, chromium, checkout, framework):
    # The teardown module is named Teardown, as a project may name it: the generated finalizer must not take its name.
    _project(tmp_path, "playwright", {"headless": True}, [
        ("Test Setup", "Open"), ("Place order", "Place"), ("Broken checkout", "Break"), ("Test Teardown", "Teardown"),
    ], [
        ("Open", "Launch App", checkout),
        ("Place", "Press Element", "css=#checkout"),
        ("Place", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        ("Break", "Launch App", checkout + "?broken=1"),
        ("Break", "Press Element", "css=#checkout"),
        ("Break", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        # Only the broken checkout shows #error: its teardown fails too, which says the teardown ran after the step failed.
        ("Teardown", "Assert Presence", "css=#error[hidden]", "0"),
    ])
    passed, report = _run_generated(tmp_path, cli, framework)
    assert passed == {"place order": True, "broken checkout": False}
    assert "#receipt" in report
    assert "#error[hidden]" in report


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_a_case_with_a_fallback_driver_starts_fresh_on_the_first_driver(tmp_path, chromium, server_url, checkout, runner):
    _project(tmp_path, "playwright", {"headless": True}, [("Place order", "Place"), ("Broken checkout", "Break")], [
        ("Place", "Launch App", checkout),
        ("Place", "Press Element", "css=#checkout"),
        ("Place", "Assert Presence", "css=#receipt:not([hidden])", "0"),
        ("Break", "Launch App", checkout + "?broken=1"),
        ("Break", "Press Element", "css=#checkout"),
        ("Break", "Assert Presence", "css=#receipt:not([hidden])", "0"),
    ])
    config = json.loads((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    config["driver_sources"].append({"selenium": {"enabled": True, "url": server_url, "capabilities": WEBDRIVER_BROWSERS["chrome"]}})
    config["elements_sources"].append({"selenium_find_element": {"enabled": True}})
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")

    _run_and_fail(tmp_path, runner)
    cases = _cases(tmp_path)
    assert {name: case.get("status") for name, case in cases.items()} == {"Place order": "PASS", "Broken checkout": "FAIL"}
    assert "receipt" in cases["Broken checkout"].find("failure").get("message", "")


def test_a_fallback_driver_with_a_kept_profile_refuses_the_run(tmp_path, capfd, chromium, server_url, checkout):
    _project(tmp_path, "playwright", {"headless": True}, [("Place order", "Place")], [("Place", "Launch App", checkout)])
    config = json.loads((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    config["driver_sources"].append({"selenium": {"enabled": True, "url": server_url, "capabilities": _kept_profile("chrome", tmp_path / "p")}})
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")

    assert run_project(str(tmp_path), use_printer=False) is False
    shown = "".join(capfd.readouterr())
    assert "temporary profile" in " ".join(shown.replace("│", " ").split())
    assert not (tmp_path / "p").exists()


def test_a_fresh_start_falls_back_while_the_first_driver_is_down_and_ends_the_fallback_session_after(
        tmp_path, monkeypatch, server_url, checkout):
    playwright_api = pytest.importorskip("playwright.async_api")
    from optics_framework.optics import Optics
    launch, launches = playwright_api.BrowserType.launch, []

    async def down_twice(self, *args, **kwargs):
        launches.append(kwargs.get("channel"))
        if len(launches) <= 2:
            raise playwright_api.Error("demo: the browser did not start")
        return await launch(self, *args, **kwargs)

    monkeypatch.setattr(playwright_api.BrowserType, "launch", down_twice)
    def sessions():
        return json.load(urllib.request.urlopen(f"{server_url}/sessions", timeout=10))["value"]  # nosec B310

    optics = Optics({
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True, "channel": "chrome"}}},
                           {"selenium": {"enabled": True, "url": server_url, "capabilities": WEBDRIVER_BROWSERS["chrome"]}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}, {"selenium_find_element": {"enabled": True}}],
    })
    try:
        optics.start_fresh_session()
        optics.launch_app(checkout)
        optics.press_element("css=#checkout")
        on_selenium = len(sessions())
        optics.start_fresh_session()
        after = len(sessions())
        optics.launch_app(checkout)
        optics.assert_presence("css=#empty:not([hidden])", "0")
    finally:
        optics.quit()
    assert (len(launches), on_selenium, after) == (3, 1, 0)


@pytest.mark.parametrize("framework", ["pytest", "robot"])
def test_a_generated_suite_refuses_a_driver_that_cannot_start_a_case_afresh(tmp_path, cli, framework):
    _project(tmp_path, "appium", {"platformName": "Android", "appium:appPackage": "com.example.shop"},
             [("Place order", "Place")], [("Place", "Launch App")], "http://127.0.0.1:9")
    passed, report = _run_generated(tmp_path, cli, framework)
    assert passed == {"place order": False}
    assert "'case_isolation' is not supported by the Appium driver" in report


def test_a_generated_robot_teardown_runs_on_a_device_named_and(tmp_path, cli, chromium, checkout):
    # Robot's Run Keywords reads a bare AND as its separator, in a device's name as in a module's.
    config = {"case_isolation": True, "save_captures": False, "halt_duration": 0,
              "elements_sources": [{"playwright_find_element": {"enabled": True}}],
              "devices": {"AND": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]}}}
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    _write_csv(tmp_path / "cases.csv", ("test_case", "test_step", "device"), [("Place order", "Place", "AND"), ("Test Teardown", "Check", "AND")])
    _write_csv(tmp_path / "modules.csv", ("module_name", "module_step", "param_1", "param_2"), [
        ("Place", "Launch App", checkout), ("Place", "Press Element", "css=#checkout"),
        ("Check", "Assert Presence", "css=#receipt:not([hidden])", "0"),
    ])
    passed, report = _run_generated(tmp_path, cli, "robot")
    assert passed == {"place order": True}, report


def test_a_driver_that_fails_its_fresh_start_keeps_nothing_of_the_case_before(tmp_path, chromium, server_url, checkout, monkeypatch):
    from selenium.common.exceptions import WebDriverException
    from selenium.webdriver.remote.webdriver import WebDriver
    from optics_framework.optics import Optics
    quit_session, quits = WebDriver.quit, []

    def first_quit_fails(self):
        quits.append(self.session_id)
        if len(quits) == 1:
            raise WebDriverException("demo: the old session did not end")
        return quit_session(self)

    monkeypatch.setattr(WebDriver, "quit", first_quit_fails)
    optics = Optics({
        "driver_sources": [{"selenium": {"enabled": True, "url": server_url, "capabilities": WEBDRIVER_BROWSERS["chrome"]}},
                           {"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"selenium_find_element": {"enabled": True}}, {"playwright_find_element": {"enabled": True}}],
    })
    try:
        optics.start_fresh_session()
        optics.launch_app(checkout)
        optics.press_element("css=#checkout")
        optics.start_fresh_session()
        optics.launch_app(checkout)
        receipt = optics.execute_script("return 'receipt: ' + localStorage.getItem('demo-receipt')")
    finally:
        optics.quit()
    assert receipt == "receipt: null"
