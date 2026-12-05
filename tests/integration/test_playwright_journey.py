"""Web journeys against a local fixture site in headless Playwright browsers."""

import asyncio
import contextlib
import functools
import csv
import gzip
import http.server
import io
import itertools
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit
from html import escape
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402

pytestmark = pytest.mark.black_box


@pytest.fixture(autouse=True)
def _local_full_mcp(monkeypatch):
    from optics_framework.common import expose_api
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")


FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()
JOURNEY_ENGINES = os.environ.get("OPTICS_TEST_PLAYWRIGHT_ENGINES", "chromium").split(",")
USER_AGENT_TOKENS = {"chromium": "Chrome/", "firefox": "Firefox/", "webkit": "Version/"}
TOUCH_PROFILES = [
    (engine, device)
    for engine, device in (("chromium", "Pixel 7"), ("webkit", "iPhone 15"))
    if engine in JOURNEY_ENGINES
]

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        element_timeout_ms: 3000
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""


def _browser_config(engine, device=None):
    settings = f"        headless: true\n        browser: {engine}"
    if device is not None:
        settings += f"\n        device: {device}"
    return CONFIG.replace("        headless: true", settings)


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture(scope="module")
def full_chromium():
    """Skip where only the headless shell is installed: it names itself HeadlessChrome in its client hints."""
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, channel="chromium")
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"the full Chromium build is not installed for Playwright: {e}")


def _project(tmp_path, steps, config=CONFIG, launch_url=STORE_URL):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{launch_url}",
        *(f"Journey,{step}" for step in steps),
        "Close Store,Close And Terminate App",
    ]
    files = {
        "config.yaml": config,
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": ELEMENTS,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


TEST_CASES = """\
test_case,test_step
Suite Setup,Open Store
Shop,Journey
Suite Teardown,Close Store
"""

ELEMENTS = """\
Element_Name,Element_ID,Element_ID_2
email_field,Email,
password_field,"[data-testid=""password""]",
sign_in,#stale-sign-in-id,Sign in
welcome,#welcome,
orders_link,"role=link[name=""Orders""]",
orders_heading,text=Your orders,
"""


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_suite_replays_a_sign_in_journey(tmp_path, engine):
    browser_token = USER_AGENT_TOKENS[engine]
    project = _project(tmp_path, [
        f"Assert Presence,css=html[data-user-agent*='{browser_token}'],3",
        "Enter Text,${email_field},ava@example.com",
        "Enter Text,${password_field},@:secret",
        "Press Element,${sign_in}",
        "Assert Presence,${welcome}",
        "Validate Element,Welcome",
        "Press Element,${orders_link}",
        "Assert Presence,${orders_heading}",
        "Go Back",
        "Assert Presence,Sign in",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


def _strict_config(engine, strict):
    return _browser_config(engine) + f"strict_element_match: {str(strict).lower()}\n"


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_strict_element_match_tells_a_near_miss_from_the_label(tmp_path, engine):
    exact = _project(tmp_path / "exact", ["Assert Presence,text=Sign in,2"], config=_strict_config(engine, True))
    near = _project(tmp_path / "near", ["Assert Presence,text=Sign,2"], config=_strict_config(engine, True))
    loose = _project(tmp_path / "loose", ["Assert Presence,text=Sign,2"], config=_strict_config(engine, False))

    assert run_project(exact, use_printer=False) is True
    assert run_project(near, use_printer=False) is False
    assert run_project(loose, use_printer=False) is True


def test_closing_and_reopening_browser_flushes_events_only_on_quit(tmp_path, monkeypatch):
    from optics_framework.optics import Optics

    event_config = tmp_path / "events.json"
    event_config.write_text("{}")
    with Optics() as optics:
        optics.setup(config={
            "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
            "elements_sources": [],
            "event_attributes_json": str(event_config),
            "execution_output_path": str(tmp_path),
        })
        event_sdk = optics.session_manager.get_session(optics.session_id).event_sdk
        batches = []

        def record_batch(events):
            batches.append([event["eventName"] for event in events])
            return True

        monkeypatch.setattr(event_sdk, "send_batch_events", record_batch)
        for name in ("First browser", "Second browser"):
            optics.launch_app(event_name=name)
            optics.close_and_terminate_app()
            assert batches == []

    assert batches == [["First browser", "Second browser"]]


def test_a_browser_that_never_answers_close_still_ends_the_run(tmp_path, monkeypatch):
    async def never_answers(*args, **kwargs):
        await asyncio.Event().wait()

    real_new_page = playwright_api.BrowserContext.new_page

    async def stalled_cleanup_page(self, *args, **kwargs):
        # Stall clipboard clearing on teardown so both it and browser.close() consume half of
        # action_timeout_ms each, proving terminate() still leaves DRIVER_EXIT_S for pw.stop().
        if self.pages:
            await asyncio.Event().wait()
        return await real_new_page(self, *args, **kwargs)

    monkeypatch.setattr(playwright_api.Browser, "close", never_answers)
    monkeypatch.setattr(playwright_api.BrowserContext, "new_page", stalled_cleanup_page)
    config = CONFIG.replace("element_timeout_ms: 3000", "element_timeout_ms: 3000\n        action_timeout_ms: 2000")
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'clipboard.html').as_uri()}",
        "Press Element,Copy code",
        "Get Clipboard Text,store_as=copied",
    ], config=config)
    assert run_project(project, use_printer=False) is True


def test_a_missing_css_element_fails_the_run(tmp_path):
    project = _project(tmp_path, ["Assert Presence,#not-on-the-page,2"])
    assert run_project(project, use_printer=False) is False


@pytest.mark.parametrize("show_error", [False, True], ids=["hidden-errors-only", "visible-error"])
def test_final_screen_error_detection_ignores_hidden_web_text(tmp_path, show_error):
    page = tmp_path / "errors.html"
    banner = "<p>Account locked</p>" if show_error else "<p hidden>Account locked</p>"
    page.write_text(
        "<!doctype html><title>Service offline</title><style>.unseen { display: none; }</style>"
        "<h1>Dashboard ready</h1><div class='unseen'><p>Session expired</p></div>" + banner,
        encoding="utf-8",
    )
    project = _project(tmp_path, [
        f"Launch App,{page.as_uri()}",
        "Assert Presence,Dashboard ready,2",
    ])
    (tmp_path / "test_data/error_definitions.csv").write_text(
        "error_code,match_string,description,severity\n"
        "TITLE,Service offline,Page title,high\n"
        "HIDDEN,Session expired,Hidden dialog,high\n"
        "LOCKED,Account  locked,Account dialog,high\n",
        encoding="utf-8",
    )

    assert run_project(project, use_printer=False) is (not show_error)
    report = ElementTree.parse(tmp_path / "execution_output/junit_output.xml")
    detections = report.findall(".//testcase[@name='on-screen-error-detection']/failure")
    assert [failure.get("code") for failure in detections] == (["LOCKED"] if show_error else [])


@pytest.mark.parametrize(
    ("close_browser", "native_runner", "blocked_source"),
    [(True, False, False), (False, False, False), (True, True, False), (True, True, True)],
)
def test_runner_reports_errors_on_the_final_screen(tmp_path, close_browser, native_runner, blocked_source):
    page = tmp_path / "error.html"
    page.write_text("<h1>Session expired</h1>", encoding="utf-8")
    project = _project(tmp_path, [f"Launch App,{page.as_uri()}", "Assert Presence,Session expired,2"])
    if not close_browser:
        (tmp_path / "test_cases/test_cases.csv").write_text(
            TEST_CASES.replace("Suite Teardown,Close Store\n", ""), encoding="utf-8",
        )
    (tmp_path / "test_data/error_definitions.csv").write_text(
        "error_code,match_string,description,severity\nEXPIRED,Session expired,Expired session,high\n",
        encoding="utf-8",
    )
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    env = {**os.environ, **dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(run_temp))}
    output = tmp_path / "execution_output"
    if blocked_source:
        (output / "page_sources_log.html").mkdir(parents=True)

    runner_args = [] if native_runner else ["--runner", "pytest"]
    result = subprocess.run(
        [sys.executable, "-m", "optics_framework.helper.cli", "execute", project, *runner_args],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    report = ElementTree.parse(output / "junit_output.xml")
    detections = report.findall(".//testcase[@name='on-screen-error-detection']/failure")
    assert [failure.get("code") for failure in detections] == ["EXPIRED"]
    assert len(list(output.glob("*-end_of_run.jpg"))) == 1
    assert len(list(output.glob("detected_errors_*.json"))) == 1
    if native_runner and not blocked_source:
        assert "Session expired" in (output / "page_sources_log.html").read_text(encoding="utf-8")
    elif not native_runner:
        assert not (output / "page_sources_log.html").exists()


@pytest.mark.parametrize("hidden_root", ["body", "html", None])
def test_final_screen_reuses_page_source_and_checks_rendered_body(tmp_path, monkeypatch, hidden_root):
    from optics_framework.common.strategies import StrategyManager

    capture = StrategyManager.capture_pagesource_from
    captures = 0

    def capture_once(manager):
        nonlocal captures
        captures += 1
        if captures > 1:
            raise RuntimeError("The final page source has already been read")
        return capture(manager)

    monkeypatch.setattr(StrategyManager, "capture_pagesource_from", capture_once)
    style = f"<style>{hidden_root} {{ display: none }}</style>" if hidden_root else ""
    page = tmp_path / "error.html"
    page.write_text(f"<!doctype html>{style}<body><p>Session expired</p></body>", encoding="utf-8")
    project = _project(tmp_path, [f"Launch App,{page.as_uri()}"])
    (tmp_path / "test_data/error_definitions.csv").write_text(
        "error_code,match_string,description,severity\nEXPIRED,Session expired,Expired session,high\n",
        encoding="utf-8",
    )

    assert run_project(project, use_printer=False) is bool(hidden_root)
    assert captures == 1
    output = tmp_path / "execution_output"
    assert "Session expired" in (output / "page_sources_log.html").read_text(encoding="utf-8")
    report = ElementTree.parse(output / "junit_output.xml")
    failures = report.findall(".//testcase[@name='on-screen-error-detection']/failure")
    assert [failure.get("code") for failure in failures] == ([] if hidden_root else ["EXPIRED"])


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_unreadable_final_screen_reports_an_incomplete_check(tmp_path, monkeypatch, runner):
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    def unreadable_text(self):
        raise RuntimeError("The page navigated while reading its text")

    monkeypatch.setattr(PlaywrightFindElement, "get_rendered_page_text", unreadable_text)
    monkeypatch.setattr(PlaywrightPageSource, "get_rendered_page_text", unreadable_text)
    page = tmp_path / "hidden-error.html"
    page.write_text("<h1>Welcome</h1><p hidden>Session expired</p>", encoding="utf-8")
    project = _project(tmp_path, [f"Launch App,{page.as_uri()}", "Assert Presence,Welcome,2"])
    (tmp_path / "test_data/error_definitions.csv").write_text(
        "error_code,match_string,description,severity\nEXPIRED,Session expired,Expired session,high\n",
        encoding="utf-8",
    )

    assert run_project(project, runner=runner, use_printer=False) is False
    output = tmp_path / "execution_output"
    report = ElementTree.parse(output / "junit_output.xml")
    error = report.find(".//testcase[@name='on-screen-error-check-incomplete']/error")
    assert error is not None
    assert "Could not read the final screen" in error.get("message", "")
    assert report.find(".//testcase[@name='on-screen-error-detection']") is None
    assert not list(output.glob("detected_errors_*.json"))


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize(("detect", "query"), [
    pytest.param({"text_contains": ["Checkout notice Cookie preferences"]}, "", id="text"),
    pytest.param({"resource_id": "consent"}, "", id="id"),
    pytest.param({"xpath": "//h1[@id='consent-title']"}, "", id="xpath"),
    pytest.param({"resource_id": "consent"}, "?collapse", id="zero-size-id"),
    pytest.param({"xpath": "boolean(//*[@id='consent'])"}, "", id="boolean-xpath"),
    pytest.param({"xpath": "//button[@id='dismiss']"}, "?collapse", id="clipped-child-xpath"),
    pytest.param(
        {"xpath": "contains(string(//body), 'Cookie preferences') and not(contains(string(//body), 'Archived notice'))"},
        "", id="boxless-text-xpath",
    ),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?collapse", id="clipped-text"),
    pytest.param({"xpath": "//h1/text()[contains(., 'Checkout notice')]"}, "", id="tail-text-xpath"),
    pytest.param({"xpath": "//h1/span/text()[contains(., 'Cookie preferences')]"}, "", id="boxless-text-node-xpath"),
    pytest.param({"resource_id": "consent"}, "?fade=dialog", id="transparent-dialog"),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?fade=ancestor", id="transparent-ancestor"),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?fixed", id="fixed-dialog"),
    pytest.param({"resource_id": "consent"}, "?popover", id="popover-in-transparent-wrapper"),
    pytest.param({"xpath": "//html[@lang='en']//dialog[@id='consent']"}, "", id="document-xpath"),
])
def test_checkout_resumes_after_dismissing_a_popup(tmp_path, engine, detect, query):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'checkout-popup.html').as_uri()}{query}",
        "Assert Presence,#pay,1",
        "Press Element,#pay",
        "Assert Presence,#paid,1",
    ], config=_browser_config(engine))
    (tmp_path / "popup_rules.json").write_text(json.dumps([{
        "name": "Cookie consent",
        "detect": detect,
        "action": {"type": "tap", "target": "css=#consent #dismiss"},
    }]), encoding="utf-8")

    assert run_project(project, use_printer=False) is True


@pytest.fixture
def popup_driver(engine):
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"browser": engine, "headless": True}})
    try:
        driver.launch_app()
        yield driver
    finally:
        driver.terminate()


def _read_popup_screen(driver):
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement

    source, _ = PlaywrightFindElement(driver).get_page_source()
    return driver.popup_screen(source)


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_popup_screen_matches_visible_popover_text_and_id(engine, popup_driver):
    from optics_framework.common.models import PopupDetect

    popup_driver.execute_script("html => { document.body.innerHTML = html; }", """
        <div style="opacity:0;overflow:hidden;height:0">
            <div id="consent" popover role="dialog"><h2>Cookie settings</h2></div>
        </div>
    """)
    for script, visible in (
        ("() => document.querySelector('#consent').showPopover()", True),
        ("() => { document.querySelector('#consent').style.opacity = '0'; }", False),
        ("() => { const popover = document.querySelector('#consent'); popover.style.opacity = ''; popover.hidePopover(); }", False),
    ):
        popup_driver.execute_script(script)
        screen = _read_popup_screen(popup_driver)
        assert screen.has_dialog() is visible
        assert bool(screen.matches(PopupDetect(resource_id="consent"))) is visible
        assert bool(screen.matches(PopupDetect(text_contains=["Cookie settings"]))) is visible


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_popup_screen_reports_the_last_visible_dialog_and_its_labels(engine, popup_driver):
    popup_driver.execute_script("html => { document.body.innerHTML = html; }", """
        <p id="section">Checkout</p>
        <div role="dialog"><h2>Background dialog</h2></div>
        <div id="front" aria-modal="true" aria-labelledby="section hidden title">
            <div style="position:fixed;top:200px">
                <h2 hidden id="hidden">Hidden heading</h2><h2 id="title">Cookie settings</h2>
            </div>
        </div>
        <div role="dialog" style="opacity:0"><h2>Transparent dialog</h2></div>
    """)
    screen = _read_popup_screen(popup_driver)
    assert screen.popup_title() == "Checkout Cookie settings"
    assert screen.popup_text() == "Cookie settings"

    popup_driver.execute_script("() => document.querySelector('#front').removeAttribute('aria-labelledby')")
    assert _read_popup_screen(popup_driver).popup_title() == "Cookie settings"


def test_an_unrecognised_checkout_popup_reports_its_title(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'checkout-popup.html').as_uri()}",
        "Assert Presence,#pay,1",
    ])
    (tmp_path / "popup_rules.json").write_text(json.dumps([{
        "name": "Updates",
        "detect": {"resource_id": "updates"},
        "action": {"type": "none"},
        "then": "fail_step",
    }]), encoding="utf-8")

    assert run_project(project, use_printer=False) is False
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    assert "A popup with no rule is on screen" in report
    assert "Cookie preferences" in report


def test_a_failed_step_leaves_the_screen_elements(tmp_path):
    project = _project(tmp_path, ["Press Element,#not-on-the-page"])

    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [f["step"] for f in failures] == ["Press Element (#not-on-the-page)"]
    assert any(e.get("label") == "Sign in" for e in failures[0]["elements"])


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
@pytest.mark.parametrize(("enabled", "passes", "teardown"), [
    (False, False, True),
    (True, True, True),
    (True, False, True),
    (True, False, False),
], ids=["off", "pass", "fail-with-teardown", "fail-with-open-browser"])
def test_browser_traces_are_retained_only_on_opted_in_failure(tmp_path, enabled, passes, teardown, runner):
    config = CONFIG.replace("        headless: true", "        headless: true\n        trace_on_failure: true") if enabled else CONFIG
    target = "Sign in" if passes else "#not-on-the-page"
    project = _project(tmp_path, [f"Assert Presence,{target},1"], config=config)
    if not teardown:
        (tmp_path / "test_cases" / "test_cases.csv").write_text(
            TEST_CASES.replace("Suite Teardown,Close Store\n", ""), encoding="utf-8",
        )

    if runner == "pytest" and not passes:
        from optics_framework.common.error import OpticsError

        with pytest.raises(OpticsError, match="Pytest execution failed"):
            run_project(project, runner=runner, use_printer=False)
    else:
        assert run_project(project, runner=runner, use_printer=False) is passes
    traces = list((tmp_path / "execution_output").glob("playwright-traces-*/trace.zip"))
    if enabled and not passes:
        (trace,) = traces
        with ZipFile(trace) as archive:
            assert archive.testzip() is None
            browser_events = [
                json.loads(line) for line in archive.read("trace.trace").decode("utf-8").splitlines()
            ]
        assert any(event.get("method") == "goto" and event.get("params", {}).get("url") == STORE_URL
                   for event in browser_events)
        assert any(event["type"] == "frame-snapshot" for event in browser_events)
    else:
        assert not traces


def test_trace_export_timeout_still_closes_the_browser(tmp_path, monkeypatch):
    from optics_framework.engines.drivers.playwright import Playwright

    browser_launch = playwright_api.BrowserType.launch
    context_tracing = playwright_api.BrowserContext.tracing.fget
    browsers = []
    stalled_exports = []

    async def record_browser(browser_type, **options):
        browser = await browser_launch(browser_type, **options)
        browsers.append(browser)
        return browser

    async def stall_export(**_options):
        stalled_exports.append(True)
        await asyncio.Future()

    def tracing_with_stalled_export(context):
        tracing = context_tracing(context)
        monkeypatch.setattr(tracing, "stop", stall_export)
        return tracing

    monkeypatch.setattr(playwright_api.BrowserType, "launch", record_browser)
    monkeypatch.setattr(playwright_api.BrowserContext, "tracing", property(tracing_with_stalled_export))
    monkeypatch.setattr(Playwright, "TRACE_EXPORT_TIMEOUT_S", 0.05, raising=False)
    config = CONFIG.replace(
        "        headless: true",
        "        headless: true\n        trace_on_failure: true\n        action_timeout_ms: 1000",
    )
    project = _project(tmp_path, ["Assert Presence,Sign in,1"], config=config)

    assert run_project(project, use_printer=False) is True
    (browser,) = browsers
    assert stalled_exports == [True]
    assert not browser.is_connected()
    assert not list((tmp_path / "execution_output").glob("playwright-traces-*"))


def test_browser_relaunch_survives_trace_export_past_the_old_deadline(tmp_path, monkeypatch):
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {
        "headless": True,
        "trace_on_failure": True,
        "connect_timeout_ms": 1000,
        "navigation_timeout_ms": 1000,
        "action_timeout_ms": 1000,
    }})

    async def slow_export(tracing, **options):
        # Hold this export beyond the configured ordinary launch budget.
        await asyncio.sleep(driver._launch_budget_s() + 0.5)
        return await stop(tracing, **options)

    try:
        driver.launch_app()
        finish = driver.start_run_artifacts(str(tmp_path))
        browser = driver._browser
        driver.run(driver.page.close())
        tracing_type = type(driver._context.tracing)
        stop = tracing_type.stop
        with monkeypatch.context() as patch:
            patch.setattr(tracing_type, "stop", slow_export)
            assert driver.launch_app() == "PLAYWRIGHT_SESSION"
        assert not browser.is_connected()
        assert driver._browser.is_connected()
        assert not driver.page.is_closed()
        paths = finish(True)
        assert {path.name for path in paths} == {"trace.zip", "trace (1).zip"}
        for path in paths:
            with ZipFile(path) as archive:
                assert archive.testzip() is None
    finally:
        driver.terminate()


# Neither page sets a meta viewport, so the phone profile zooms them out and taps by hand.
@pytest.mark.parametrize("engine,device", [("chromium", None), *TOUCH_PROFILES])
@pytest.mark.parametrize(("page", "button", "webkit_reason"), [
    ("orders.html", "Reorder", "The element is disabled."),
    ("covered.html", "Pay", "No tested point can receive a tap."),
], ids=["disabled", "covered"])
def test_pressing_a_button_that_cannot_take_the_press_fails(tmp_path, engine, device, page, button, webkit_reason):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / page).as_uri()}",
        f"Assert Presence,{button},3",
        f"Press Element,{button}",
    ], config=_browser_config(engine, device))
    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [failure["step"] for failure in failures] == [f"Press Element ({button})"]
    if engine == "webkit":
        report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
        failed_press = report.find(".//kw[@name='Press Element'][@status='FAIL']")
        assert failed_press is not None
        assert webkit_reason in failed_press.attrib["message"]


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_the_report_shows_how_long_each_step_looked_with_each_strategy(tmp_path, cli, runner):
    project = _project(tmp_path, ["Press Element,${sign_in}", "Assert Presence,${welcome}", "Press Element,#not-on-the-page"])

    assert cli("execute", project, "--runner", runner, "--output", "none").returncode == 1
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    found, asserted, missing = [kw for kw in report.iter("kw") if kw.get("name") in ("Press Element", "Assert Presence")]
    for kw in (found, asserted, missing):
        lookups = {lookup.get("strategy"): float(lookup.get("time")) for lookup in kw.findall("lookup")}
        assert "Text" in lookups
        # The pytest runner gives a step no elapsed. Elapsed has 2 decimals and each lookup 3, so allow for rounding.
        if kw.get("elapsed") is not None:
            assert sum(lookups.values()) <= float(kw.get("elapsed")) + 0.005 + 0.0005 * len(lookups)
    # ${sign_in} names a stale id first, which waits out element_timeout_ms before "Sign in" matches.
    assert float(found.find("lookup[@strategy='Text']").get("time")) >= 3.0
    assert (asserted.get("status"), missing.get("status")) == ("PASS", "FAIL")


def test_typing_into_a_caption_reaches_the_field_it_names(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'fields.html').as_uri()}",
        "Enter Text,Mobile Number,9876543210",
        "Enter Text,text=First Name,John",
        "Enter Text,Last Name,Doe",
        "Assert Presence,text=9876543210/John/Doe,2",
    ])

    assert run_project(project, use_printer=False) is True


def test_a_suite_acts_inside_nested_iframes(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'frames.html').as_uri()}",
        "Enter Text,Card number,4242",
        # The top document wins a text both it and a frame hold; frame= picks the frame's.
        "Press Element,Pay now",
        "Assert Presence,Top pay pressed,2",
        "Press Element,frame=#checkout >> Pay now",
        "Assert Presence,Paid with 4242,2",
        "Press Element,Accept terms",
        "Assert Presence,Terms accepted,2",
    ])

    assert run_project(project, use_printer=False) is True


def test_assert_text_reads_a_field_and_fails_on_a_wrong_value(tmp_path):
    fields = (FIXTURE / "fields.html").as_uri()
    steps = [f"Launch App,{fields}", "Enter Text,Mobile Number,9876543210"]
    right = _project(tmp_path / "right", [*steps, 'Assert Text,css=input[type="tel"],9876543210,2'])
    wrong = _project(tmp_path / "wrong", [*steps, 'Assert Text,css=input[type="tel"],1234567890,2'])

    assert run_project(right, use_printer=False) is True
    assert run_project(wrong, use_printer=False) is False


def test_visibility_fails_for_an_element_its_parent_clips(tmp_path):
    orders = (FIXTURE / "orders.html").as_uri()
    visible = _project(tmp_path / "visible", [f"Launch App,{orders}", "Assert Visibility,Your orders,2"])
    clipped = _project(tmp_path / "clipped", [f"Launch App,{orders}", "Assert Visibility,Gift wrap,2"])
    assert run_project(visible, use_printer=False) is True
    assert run_project(clipped, use_printer=False) is False


@pytest.fixture
def site_headers():
    """A local site and the identity headers every request to it carried."""
    received: list[dict[str, str]] = []

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append({name.lower(): value for name, value in self.headers.items()})
            body = b"<html><body><h1>Welcome</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", received
    server.shutdown()
    server.server_close()


def test_a_headless_browser_does_not_call_itself_headless_to_the_site(tmp_path, site_headers, full_chromium):
    url, received = site_headers
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"])

    assert run_project(project, use_printer=False) is True
    identity = [(name, value) for request in received for name, value in request.items() if name in ("user-agent", "sec-ch-ua")]
    assert {name for name, _ in identity} == {"user-agent", "sec-ch-ua"}
    assert not [value for _, value in identity if "headless" in value.lower()]


def test_a_headless_run_falls_back_to_the_headless_shell_where_new_headless_cannot_start(tmp_path, monkeypatch, site_headers):
    url, received = site_headers
    launched = []
    launch = playwright_api.BrowserType.launch

    async def launch_without_new_headless(self, **options):
        launched.append(options.get("channel"))
        if options.get("channel") == "chromium":
            raise playwright_api.Error("Executable doesn't exist")
        return await launch(self, **options)

    monkeypatch.setattr(playwright_api.BrowserType, "launch", launch_without_new_headless)
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"])

    assert run_project(project, use_printer=False) is True
    assert launched == ["chromium", None]
    assert "headless" not in received[-1]["user-agent"].lower()


@pytest.fixture
def remote_headless_chromium(tmp_path, full_chromium):
    """A headless Chromium started on its own, and the debugging url a remote browser entry points at."""
    async def executable():
        async with playwright_api.async_playwright() as pw:
            return pw.chromium.executable_path

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    browser = subprocess.Popen(
        [asyncio.run(executable()), "--headless=new", "--no-sandbox", f"--remote-debugging-port={port}",
         f"--user-data-dir={tmp_path / 'remote-profile'}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            if os.environ.get("CI"):
                pytest.fail("a headless Chromium would not open its debugging port")
            pytest.skip("a headless Chromium would not open its debugging port")
        yield f"http://127.0.0.1:{port}"
    finally:
        browser.terminate()
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            browser.kill()
            browser.wait()


def test_a_remote_headless_browser_keeps_the_user_agent_it_reports(tmp_path, site_headers, remote_headless_chromium):
    url, received = site_headers
    config = CONFIG.replace("      enabled: true\n      capabilities:", f"      enabled: true\n      url: {remote_headless_chromium}\n      capabilities:", 1)
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"], config=config)

    assert run_project(project, use_printer=False) is True
    assert "HeadlessChrome" in received[-1]["user-agent"]


async def test_mcp_session_offers_unique_locators_for_the_suite():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session", {"driver": "playwright", "capabilities": {"headless": True}}
        )
        session_id = started.content[0].text.split()[1]
        try:
            await client.call_tool(
                "launch_app", {"session_id": session_id, "app_identifier": STORE_URL}
            )
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            compact = json.loads(resource[0].text)
            locators = {el["label"]: el.get("loc") for el in compact}

            assert locators["Email"] == "css=#email"
            assert locators["Password"] == 'css=[data-testid="password"]'
            # The full list that screenshot inspectors read has the same rows and locators.
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            full = json.loads(screen[0].text)["elements"]
            assert len(full) == len(compact)
            assert {el.get("loc") for el in full} == {el.get("loc") for el in compact}

            for element, text in ((locators["Email"], "ava@example.com"), ("Password", "secret")):
                await client.call_tool(
                    "enter_text", {"session_id": session_id, "element": element, "text": text}
                )
            await client.call_tool("press_element", {"session_id": session_id, "element": "Sign in"})
            await client.call_tool(
                "assert_presence", {"session_id": session_id, "elements": "Welcome, ava@example.com"}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


@pytest.fixture
def cross_origin_frames():
    """frames.html on 127.0.0.1 with its checkout frame on localhost, another site, so Chromium runs it out of process."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=FIXTURE))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    yield f"http://127.0.0.1:{port}/frames.html?checkout=http://localhost:{port}/frame_checkout.html"
    server.shutdown()


async def test_mcp_lists_and_taps_elements_inside_cross_origin_iframes(cross_origin_frames):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool("start_session", {"driver": "playwright", "capabilities": {"headless": True}})
        session_id = started.content[0].text.split()[1]
        try:
            await client.call_tool("launch_app", {"session_id": session_id, "app_identifier": cross_origin_frames})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Accept terms"})
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            rows = {(el["label"], el.get("loc", "").startswith("frame=")): el for el in json.loads(resource[0].text)}
            checkout, frame_pay, terms = rows[("Checkout", False)], rows[("Pay now", True)], rows[("Accept terms", True)]

            # The nested iframe's title holds " >> ", so its frame step must keep the quoted selector whole.
            assert terms["loc"].startswith('frame=css=#checkout >> frame=css=iframe[title="Terms >> conditions"] >> ')
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            framed = [el for el in json.loads(screen[0].text)["elements"] if el.get("loc", "").startswith("frame=")]
            # An xpath is unique only in its own document, so a frame row's carries its frame steps too.
            assert framed
            assert all(el["xpath"].startswith("frame=css=#checkout >> ") for el in framed)
            left, top, right, bottom = checkout["bounds"]
            for row in (frame_pay, terms):
                x1, y1, x2, y2 = row["bounds"]
                assert left <= x1 < x2 <= right
                assert top <= y1 < y2 <= bottom

            await client.call_tool("press_element", {"session_id": session_id, "element": frame_pay["loc"]})
            await client.call_tool("press_element", {"session_id": session_id, "element": terms["loc"]})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Paid with"})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Terms accepted"})
            source = await client.read_resource(f"optics://session/{session_id}/source")
            assert "Terms accepted" in source[0].text
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


async def test_mcp_lists_and_acts_on_elements_inside_shadow_roots():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        session_id = await _core_session(client, "shadow.html")
        try:
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            elements = json.loads(resource[0].text)
            rows = [(el["label"], el.get("loc")) for el in elements]

            # Playwright's css reaches into open shadow roots and its xpath does not, so each row gets
            # a css locator that only its element matches across every root: two "Apply" buttons need their host.
            assert ("Summer sale", "css=#summer h2") in rows
            assert ("Apply", "css=#summer button.apply") in rows
            assert ("Apply", "css=#winter button.apply") in rows
            assert ("Coupon code", 'css=input[placeholder="Coupon code"]') in rows
            assert ("Pay now", 'css=[data-testid="pay"]') in rows
            # Each root is its own tree: a label names the field beside it, and the host's text
            # does not swallow the root's own heading.
            assert ("First name", "css=#first #field") in rows
            assert ("Last name", "css=#last #field") in rows
            assert "Details" in [label for label, _ in rows]
            # A host that clips its root hides what lies outside it, and so does a box that clips a slot.
            assert [el.get("offscreen") for el in elements if el["label"] == "Clipped"] == [True]
            assert [el.get("offscreen") for el in elements if el["label"] == "Slotted"] == [True]
            # A light element whose test id a shadow element shares gets another locator: css matches both.
            assert ("Save draft", 'css=save-bar [data-testid="save"]') in rows
            assert ("Save", "xpath=//button[normalize-space()='Save']") in rows

            # The full list gives a shadow element its css locator, not an xpath that cannot enter its
            # root, and numbers a light element's xpath among light elements only.
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            full = json.loads(screen[0].text)["elements"]
            xpaths = {el["text"]: el["xpath"] for el in full}
            assert xpaths["Save draft"] == 'css=save-bar [data-testid="save"]'
            assert xpaths["Save"] == '//button[@data-testid="save"]'
            assert not [el["xpath"] for el in full if "/template/" in el["xpath"] and "name=" not in el["xpath"]]
            # An xpath reads only light text, so a host's xpath leaves out its root's text.
            assert "Details" not in xpaths["Summary"]
            # A host's light text still counts, so the plain div with the same text is numbered after it.
            assert [el["xpath"] for el in full if el["text"] == "Heads up"][1] == '(//div[normalize-space(.)="Heads up"])[2]'
            # An xpath whose attribute value holds "/template/" still names a light element.
            assert ("Odd name", 'css=input[name="/template/"]') in rows
            # The page source, as failure dumps and the source resource read it, holds the shadow roots.
            source = await client.read_resource(f"optics://session/{session_id}/source")
            assert '<template shadowrootmode="open">' in json.loads(source[0].text)["page_source"]

            async def run(tool, **params):
                await client.call_tool(tool, {"session_id": session_id, **params})

            await run("press_element", element="css=#winter button.apply")
            await run("assert_presence", elements="Winter sale applied")
            await run("enter_text", element='css=input[placeholder="Coupon code"]', text="SAVE10")
            await run("press_element", element='css=[data-testid="pay"]')
            await run("assert_presence", elements="Paid with SAVE10")
            await run("press_element", element="xpath=//button[normalize-space()='Save']")
            await run("assert_presence", elements="Draft saved")
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


def test_filtered_list_reads_a_shadow_buttons_text_from_its_own_tree(tmp_path):
    from optics_framework import Optics
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"playwright_page_source": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
    })
    try:
        optics.launch_app((FIXTURE / "shadow.html").as_uri())
        buttons = optics.get_interactive_elements(["buttons"])
    finally:
        optics.quit()
    # The browser cannot reach a shadow button by xpath, so its text comes from the parsed tree.
    assert "Save draft" in [el["text"] for el in buttons]


async def _core_session(client, page, **capabilities):
    started = await client.call_tool(
        "start_session",
        {"driver": "playwright", "app": (FIXTURE / page).as_uri(), "capabilities": {"headless": True, **capabilities}},
    )
    return started.content[0].text.split()[1]


async def test_mcp_tap_waits_through_a_blank_sign_in_hop():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "sign_in.html")
        try:
            tapped = await client.call_tool(
                "tap", {"target": "Continue with Microsoft", "expect_present": ["Settings"]}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "· verified: pass" in tapped.content[0].text
    assert '"Settings"' in tapped.content[0].text


async def test_mcp_offers_and_taps_an_option_a_script_handles():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            seen = await client.call_tool("observe", {"query": "No meetings"})
            row = seen.content[0].text.splitlines()[1]
            tapped = await client.call_tool("tap", {"target": row.split()[0], "expect_present": ["Picked No meetings"]})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '"No meetings" [tap]' in row
    assert "· verified: pass" in tapped.content[0].text


async def test_mcp_press_key_takes_key_names_and_points_refs_to_tap():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            escape = await client.call_tool("press_key", {"key": "esc"})
            ref = await client.call_tool("press_key", {"key": "e1"}, raise_on_error=False)
            unknown = await client.call_tool("press_key", {"key": "27"}, raise_on_error=False)
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert escape.content[0].text.startswith("press_key esc -> ok")
    assert 'tap(target="e1")' in ref.content[0].text
    assert "Escape" in unknown.content[0].text


async def test_mcp_session_lists_only_the_keywords_its_browser_runs():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        before = json.loads((await client.read_resource("optics://keywords"))[0].text)
        session_id = await _core_session(client, "settings.html")
        try:
            during = json.loads((await client.read_resource("optics://keywords"))[0].text)
            refused = await client.call_tool(
                "run_keyword", {"keyword": "force_terminate_app", "params": {"app_name": "x"}}, raise_on_error=False,
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    names = {entry["keyword"] for entry in during}
    assert {entry["keyword"] for entry in before} - names == {"force_terminate_app", "rotate_device", "send_app_to_background"}
    assert "press_element" in names
    assert "force_terminate_app is not supported" in refused.content[0].text
    assert "https://optics-framework.org/docs/reference/keywords/index.md" in refused.content[0].text


async def test_mcp_run_keyword_takes_one_misnamed_param_as_the_one_it_needs():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            ran = await client.call_tool(
                "run_keyword", {"keyword": "execute_script", "params": {"script": "return 1 + 1"}},
            )
            two_wrong = await client.call_tool(
                "run_keyword", {"keyword": "assert_text", "params": {"target": "e1", "value": "x"}},
                raise_on_error=False,
            )
            wrong_value = await client.call_tool(
                "run_keyword", {"keyword": "press_element", "params": {"element": "e1", "repeat": "abc"}},
                raise_on_error=False,
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "docs/reference/keywords/actions.md#press-element" in wrong_value.content[0].text
    assert "result: 2" in ran.content[0].text
    assert two_wrong.is_error
    assert "Example: run_keyword" in two_wrong.content[0].text
    assert "docs/reference/keywords/verification.md#assert-text" in two_wrong.content[0].text


async def test_mcp_get_logs_shows_the_newest_lines_when_the_reply_is_cut():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            await client.call_tool("run_keyword", {"keyword": "execute_script", "params": {
                "script": "for (let i = 0; i < 99; i++) console.warn('noise ' + i + ' ' + 'x'.repeat(60));"
                          " console.error('checkout crashed')",
            }})
            ran = await client.call_tool("run_keyword", {"keyword": "get_logs", "params": {"level": "warning"}})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    text = ran.content[0].text
    head = next(line for line in text.splitlines() if line.startswith("result: "))
    rows = [line for line in text.splitlines() if line.startswith("  ") and " console: " in line]
    assert head.startswith("result: 100 log lines, oldest first; the newest ")
    assert rows[-1].endswith(" error console: checkout crashed")
    assert not any(": noise 0 " in row for row in rows)


async def test_mcp_rows_show_what_a_field_holds_but_never_a_password():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html")
        try:
            typed = await client.call_tool("type_text", {"target": "css=#city", "text": "Paris"})
            secret = await client.call_tool("type_text", {"target": "css=#pin", "text": "hunter2"})
            ticked = await client.call_tool("tap", {"target": "css=#terms"})
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '= "Paris"' in typed.content[0].text
    assert "hunter2" not in secret.content[0].text + seen.content[0].text
    assert "(filled)" in secret.content[0].text
    assert 'input "Accept terms" [tap,toggle] (checked)' in ticked.content[0].text
    assert '= "Small"' in seen.content[0].text


async def test_mcp_selects_only_options_of_the_native_list():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html", element_timeout_ms=700)
        try:
            chosen = await client.call_tool(
                "run_keyword", {"keyword": "select_dropdown_option", "params": {"element": "css=#size", "option": "Large"}},
            )
            missing = await client.call_tool(
                "run_keyword",
                {"keyword": "select_dropdown_option", "params": {"element": "css=#size", "option": "Size guide"}},
                raise_on_error=False,
            )
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '= "Large"' in chosen.content[0].text
    assert missing.is_error
    assert "E0201" in missing.content[0].text
    assert '= "Large"' in seen.content[0].text
    assert 'button "Size guide"' in seen.content[0].text


async def test_mcp_a_large_change_lists_the_controls_first_and_counts_the_rest():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "long.html")
        try:
            shown = await client.call_tool("tap", {"target": "Show items"})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    lines = shown.content[0].text.splitlines()
    added = [line for line in lines if line.startswith("+ ")]
    assert len(added) == 40
    assert any('button "Done"' in line for line in added)
    assert "… 21 more added rows" in lines[-1]


async def test_mcp_batch_runs_steps_in_order_and_stops_at_the_first_failure():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html")
        try:
            filled = await client.call_tool("batch", {"steps": [
                {"tool": "type_text", "target": "css=#city", "text": "Paris"},
                {"tool": "tap", "target": "css=#terms"},
                {"tool": "press_key", "key": "Tab"},
            ]})
            stopped = await client.call_tool("batch", {"steps": [
                {"tool": "tap", "target": "css=#missing"},
                {"tool": "type_text", "target": "css=#city", "text": "Rome"},
            ]}, raise_on_error=False)
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    text = filled.content[0].text
    assert not filled.is_error
    assert [line.split(" -> ")[1].split()[0] for line in text.splitlines() if " -> " in line] == ["ok"] * 3
    assert '= "Paris"' in text
    assert "(checked)" in text
    assert stopped.is_error
    assert "stopped: 2 of 2 steps did not pass" in stopped.content[0].text
    assert "Rome" not in seen.content[0].text


def test_stopping_serve_closes_its_browsers():
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_find_element"],
        })
        assert started.status_code == 200, started.text
        browser = expose_api.session_manager.get_session(started.json()["session_id"]).driver.active_instance._browser
        assert browser.is_connected()

    assert not browser.is_connected()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows ends a process without a SIGTERM to handle")
async def test_stopping_mcp_closes_its_browsers():
    fastmcp = pytest.importorskip("fastmcp")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "optics_framework.helper.cli", "mcp", "--transport", "http", "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        # A wide console keeps each log message on one line.
        env={**os.environ, "COLUMNS": "400"},
    )
    try:
        for _ in range(100):
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            await asyncio.sleep(0.2)
        async with fastmcp.Client(f"http://127.0.0.1:{port}/mcp") as client:
            await client.call_tool("start_session", {"driver": "playwright", "capabilities": {"headless": True}})
        server.send_signal(signal.SIGTERM)
        output, _ = server.communicate(timeout=60)
    finally:
        server.kill()

    assert "Session terminated successfully" in output


# A page without a meta viewport is zoomed out to fit the phone.
@pytest.mark.parametrize("page", ["phone.html", "desktop_site.html"])
@pytest.mark.parametrize("engine,device", TOUCH_PROFILES)
def test_a_phone_profile_taps_and_scrolls_with_touch(tmp_path, page, engine, device):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / page).as_uri()}",
        "Assert Presence,Phone layout",
        "Press By Percentage,50,50",
        "Assert Presence,Touched",
        "Scroll,down",
        "Assert Presence,Scrolled",
        "Press Element,Buy",
        "Assert Presence,Bought",
    ], config=_browser_config(engine, device))
    assert run_project(project, use_printer=False) is True


@pytest.mark.skipif("webkit" not in JOURNEY_ENGINES, reason="requires the WebKit journey engine")
@pytest.mark.parametrize("overlay", ["center-column", "center-row", "right-edge"])
def test_zoomed_iphone_taps_the_exposed_part_of_a_button(tmp_path, overlay):
    page = (FIXTURE / "desktop_site.html").as_uri()
    project = _project(tmp_path, [
        f"Launch App,{page}#{overlay}",
        f"Assert Visibility,css=#{overlay},3",
        "Press Element,Buy",
        "Assert Presence,Bought,3",
    ], config=_browser_config("webkit", "iPhone 15"))
    assert run_project(project, use_printer=False) is True


@pytest.mark.skipif("webkit" not in JOURNEY_ENGINES, reason="requires the WebKit journey engine")
@pytest.mark.parametrize("covered", [False, True], ids=["uncovered", "exposed-edge"])
def test_zoomed_iphone_taps_a_button_in_an_offset_frame(tmp_path, covered):
    from optics_framework.engines.drivers.playwright import Playwright

    overlay = '<div style="position:absolute;inset:0 10% 0 0"></div>' if covered else ""
    frame = f"""<div style="position:relative;width:200px">
        <button style="width:100%" ontouchend="this.textContent='Tapped'">Tap me</button>{overlay}
        </div>"""
    page = tmp_path / "frame.html"
    page.write_text(f"""<!doctype html>
        <iframe style="position: absolute; left: 300px; top: 250px; width: 400px"
            srcdoc="{escape(frame, quote=True)}"></iframe>
        """, encoding="utf-8")
    driver = Playwright({"capabilities": {"browser": "webkit", "device": "iPhone 15", "headless": True}})
    try:
        driver.launch_app(page.as_uri())
        button = driver.page.frame_locator("iframe").get_by_role("button")
        driver.press_element(button)
        assert driver.get_text_element(button) == "Tapped"
    finally:
        driver.terminate()


def test_serve_refuses_read_data_from_its_environment():
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_find_element"],
        })
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
        try:
            refused = client.post(f"/v1/sessions/{session_id}/action", json={
                "mode": "keyword", "keyword": "Read Data", "params": ["${data}", "ENV:PATH"],
            })
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")

    assert refused.status_code == 400, refused.text
    assert os.environ["PATH"] not in refused.text


def test_a_launched_browser_does_not_announce_automation():
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"headless": True}})
    try:
        driver.launch_app(STORE_URL)
        assert driver.execute_script("() => navigator.webdriver") is False
    finally:
        driver.terminate()


@contextlib.contextmanager
def _driver_on(page, ready="Accept terms"):
    """A browser on frames.html once ``ready`` has loaded in its frames, closed afterwards even if it never loads."""
    from optics_framework.engines.drivers import playwright_locator
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"headless": True}})
    try:
        driver.launch_app(f"{(FIXTURE / 'frames.html').as_uri()}{page}")
        assert playwright_locator.find(driver, ready, visible_only=False, timeout_s=10)
        yield driver
    finally:
        driver.terminate()


@pytest.mark.parametrize(("page", "shown", "hidden"), [
    ("?below", "Pay now", "Accept terms"),
    ("?clipped", "Card number", "Accept terms"),
], ids=["iframe_below_the_fold", "iframe_clipped_by_its_container"])
def test_an_element_its_iframe_does_not_show_is_present_but_not_on_screen(page, shown, hidden):
    from optics_framework.engines.drivers import playwright_locator
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on(page) as driver:
        assert not playwright_locator.is_visible(driver, hidden)
        assert playwright_locator.is_visible(driver, shown)
        rows = {}
        for row in PlaywrightPageSource(driver=driver).get_interactive_elements(None):
            rows.setdefault(row["text"], row)  # the top document's comes first
    assert rows[hidden].get("offscreen") is True
    assert not rows[shown].get("offscreen")


def test_a_frame_match_below_the_page_fold_does_not_hide_the_next_one_on_screen():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("?tall&checkout=frame_twice.html", ready="Help") as driver:
        match = playwright_locator.find(driver, "Help", on_screen=True)
        box = driver.run(match.bounding_box()) if match else None
        height = driver.run(driver.page.evaluate("innerHeight"))
    assert box is not None
    assert box["y"] < height


def test_an_index_counts_the_matches_of_the_page_and_then_of_its_frames():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("") as driver:
        second = playwright_locator.find(driver, "Pay now", index=1)
        title = driver.run(second.evaluate("el => el.ownerDocument.title")) if second else None
        total = playwright_locator.count(driver, "Pay now")
    assert title == "Checkout"
    assert total == 2


def test_a_hidden_iframe_holds_present_elements_that_never_count_as_visible():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("?hidden") as driver:
        assert playwright_locator.is_present(driver, "Card number")
        assert playwright_locator.find(driver, "Card number") is None
        assert playwright_locator.count(driver, "Pay now") == 1


def test_both_page_sources_hold_each_frame_as_elements_whose_markup_never_reads_as_text():
    from lxml import etree

    from optics_framework.common.error_detection import extract_visible_text
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on("") as driver:
        sources = [source(driver=driver).get_page_source()[0] for source in (PlaywrightFindElement, PlaywrightPageSource)]
    nested = "//iframe[@id='checkout']/following-sibling::optics-frame[1]//iframe/following-sibling::optics-frame[1]//button"
    for html in sources:
        assert [button.text for button in etree.HTML(html).xpath(nested)] == ["Accept terms"]
        text = extract_visible_text(html)
        assert "Accept terms" in text
        assert not [leak for leak in ("<", "onclick", "getElementById") if leak in text]


@pytest.mark.parametrize("page", ["", "?scale"], ids=["plain_iframe", "scaled_bordered_iframe"])
def test_a_frame_row_has_the_bounds_the_browser_draws_it_at(page):
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on(page) as driver:
        rows = PlaywrightPageSource(driver=driver).get_interactive_elements(None)
        row = next(r for r in rows if r["text"] == "Accept terms")
        button = driver.page.frame_locator("#checkout").frame_locator("iframe").get_by_role("button", name="Accept terms")
        drawn = driver.run(button.bounding_box())
    expected = (drawn["x"], drawn["y"], drawn["x"] + drawn["width"], drawn["y"] + drawn["height"])
    got = tuple(row["bounds"][k] for k in ("x1", "y1", "x2", "y2"))
    # Rows are whole pixels of the page.
    assert got == pytest.approx(expected, abs=1)

@pytest.mark.parametrize("locator, reaction", [
    ("alt=Company logo", "hit alt"),
    ("title=Close dialog", "hit title"),
    ("testid=buy-btn", "hit testid"),
    ('text="Save changes"', "hit save"),
    ("loc=css:#email", "hit css"),
    ("loc=role:button[name='Save changes']", "hit save"),
    ("loc=href:/pricing", "hit href"),
])
def test_suite_presses_by_each_locator_form(tmp_path, locator, reaction):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'locators.html').as_uri()}",
        f"Press Element,{locator}",
        f"Assert Presence,{reaction}",
    ])
    assert run_project(project, use_printer=False) is True


def test_quoted_text_matches_only_the_whole_text(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'locators.html').as_uri()}",
        'Press Element,text="Save"',
    ])
    assert run_project(project, use_printer=False) is False


async def test_an_id_rung_finds_an_id_that_holds_quotes():
    from types import SimpleNamespace
    from optics_framework.common.screen_snapshot import _rid_rung

    rid = 'say "hi" it\'s\\here'
    async with playwright_api.async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(f"<button id='{rid.replace(chr(39), '&#39;')}'>Go</button><button id='x'>No</button>")
        css = _rid_rung(SimpleNamespace(web=True, rid=rid, rid_attr="id"))
        xpath = _rid_rung(SimpleNamespace(web=False, rid=rid, rid_attr="id"))
        texts = [await page.locator(rung).all_inner_texts() for rung in (css, f"xpath={xpath}")]
        await browser.close()

    assert texts == [["Go"], ["Go"]], (css, xpath)


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_journey_moves_between_windows(tmp_path, engine):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Open help",
        "Switch Window,Tools",
        "Assert Presence,Open help",
        "Switch Window,help",
        "Assert Presence,Ask a question",
        "Close Window",
        "Assert Presence,Open help",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_journey_answers_dialogs_uploads_files_and_keeps_both_downloads(tmp_path, engine):
    for name in ("notes.txt", "photo.txt"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Delete",
        "Assert Presence,Kept",
        "Handle Dialogs,accept",
        "Press Element,Delete",
        "Assert Presence,Deleted",
        "Get Dialog Message,store_as=message",
        "Assert Equality,${message},Delete the draft?",
        "Upload File,Attachment,notes.txt|photo.txt",
        'Assert Presence,"Attached: notes.txt, photo.txt"',
        "Upload File,Choose photo,photo.txt",
        "Assert Presence,Attached: photo.txt",
        "Press Element,Export",
        "Wait For Download,draft,10",
        "Press Element,Export",
        "Wait For Download,draft,10",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True
    downloads = tmp_path / "execution_output" / "downloads"
    assert (downloads / "draft.csv").read_text() == "a,b\n1,2\n"
    assert (downloads / "draft (1).csv").read_text() == "a,b\n2,3\n"


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_get_logs_reads_the_console_of_each_page_and_frame(tmp_path, engine):
    from datetime import datetime
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True, "browser": engine}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    try:
        optics.launch_app((FIXTURE / "console.html").as_uri())
        optics.assert_presence("Console ready")
        first = optics.get_logs(level="all", since_last_call="true")
        optics.press_element("Open popup")
        optics.assert_presence("Popup ready")
        later = optics.get_logs(level="error", since_last_call="true")
        newest_warning = optics.get_logs(level="warning", contains="CART", max_lines="1")
    finally:
        optics.quit()

    assert {(r["source"], r["level"], r["message"]) for r in first} >= {
        ("console", "info", "page ready"),
        ("console", "warning", "cart is almost full"),
        ("console", "error", "checkout failed"),
        ("console", "error", "frame says hi"),
    }
    assert any(r["source"] == "pageerror" and r["level"] == "error" and "late failure" in r["message"] for r in first)
    assert [r["message"] for r in later] == ["popup says hi"]
    assert [r["message"] for r in newest_warning] == ["cart is almost full"]
    assert all(datetime.fromisoformat(r["timestamp"]).tzinfo is not None for r in first + later)


def _console_page(tmp_path):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    optics.launch_app((FIXTURE / "console.html").as_uri())
    optics.assert_presence("Console ready")
    return optics


def test_get_logs_masks_a_secret_that_the_line_length_limit_cuts(tmp_path):
    optics = _console_page(tmp_path)
    try:
        optics.enter_text("css=#password", "@:hunter-two-secret")
        optics.press_element("Save draft")
        drafts = [r["message"] for r in optics.get_logs(contains="....")]
    finally:
        optics.quit()

    # The secret starts at character 1990, so the 2000-character limit cuts through it.
    assert drafts
    assert all(message.startswith("." * 1990) for message in drafts)
    assert not any("hunter" in message for message in drafts)


def test_a_new_browser_session_starts_a_new_log(tmp_path):
    optics = _console_page(tmp_path)
    try:
        optics.execute_script("console.warn('from the first browser')")
        first = optics.get_logs(contains="first browser")
        optics.close_and_terminate_app()
        optics.launch_app((FIXTURE / "console.html").as_uri())
        optics.assert_presence("Console ready")
        second = optics.get_logs(contains="first browser")
    finally:
        optics.quit()

    assert [r["message"] for r in first] == ["from the first browser"]
    assert second == []


@pytest.mark.parametrize(("option", "value"), [("max_lines", "0"), ("level", "loud")])
def test_a_refused_get_logs_leaves_its_lines_for_the_next_read(tmp_path, option, value):
    optics = _console_page(tmp_path)
    try:
        with pytest.raises(OpticsError) as refused:
            optics.get_logs(**{"level": "error", "since_last_call": "true", option: value})
        unread = optics.get_logs(level="error", since_last_call="true")
    finally:
        optics.quit()

    assert refused.value.code == Code.E0403
    assert "checkout failed" in [r["message"] for r in unread]


async def test_mcp_reads_the_session_logs_without_the_typed_password():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "console.html")
        try:
            await client.call_tool("check", {"present": ["Console ready"]})
            await client.call_tool("type_text", {"target": "css=#password", "text": "hunter-two-secret"})
            await client.call_tool("tap", {"target": "Sign in"})
            signing_in = await client.call_tool("run_keyword", {"keyword": "get_logs", "params": {"contains": "signing in"}})
            resource = json.loads((await client.read_resource(f"optics://session/{session_id}/logs"))[0].text)
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "signing in with ****" in signing_in.content[0].text
    assert "hunter-two-secret" not in signing_in.content[0].text
    assert {(r["level"], r["message"]) for r in resource} >= {("warning", "cart is almost full"), ("error", "checkout failed")}
    assert all(r["level"] in ("warning", "error") for r in resource)


def _scroll_page(tmp_path, container):
    content = '<div id="target" style="width:2000px;height:2000px">Content</div>'
    if container in {"visible", "clip"}:
        content = f'<div style="width:1800px;height:1800px;overflow:{container}">{content}</div>'
    if container in {"pane", "visible", "clip"}:
        content = f'<div id="pane" style="margin:50px;width:200px;height:200px;overflow:auto">{content}</div>'
    if container == "nested-axes":
        content = (
            '<div id="vertical" style="width:220px;height:200px;overflow-y:auto">'
            '<div id="pane" style="width:200px;height:2000px;overflow-x:auto">'
            f'{content}</div></div>'
        )
    body_style = "margin:0"
    html_style = ""
    if container.startswith("body-"):
        body_style += ";width:200px;height:200px;overflow:auto"
    if container == "body-independent":
        html_style = "overflow:auto"
    if container == "body-contained":
        body_style += ";contain:layout"
    if container == "body-content-visibility":
        body_style += ";content-visibility:auto"
    if container in {"body-inline-size", "body-size"}:
        body_style += f";container-type:{container.removeprefix('body-')}"
    if container in {"body-root-inline-size", "body-root-size"}:
        html_style = f"container-type:{container.removeprefix('body-root-')}"
    page = tmp_path / f"{container}.html"
    page.write_text(
        f'<!doctype html><html style="{html_style}"><body style="{body_style}">{content}</body></html>',
        encoding="utf-8",
    )
    selector = "body" if container.startswith("body-") else "#pane"
    read_offset = (
        "() => [window.scrollX, window.scrollY]" if container in {"viewport", "body-viewport"} else
        f"() => {{ const pane = document.querySelector('{selector}'); return [pane.scrollLeft, pane.scrollTop]; }}"
    )
    if container == "nested-axes":
        read_offset = "() => [document.querySelector('#pane').scrollLeft, document.querySelector('#vertical').scrollTop]"
    return page.as_uri(), read_offset


def _assert_scroll_offset(optics, read_offset, expected):
    deadline = time.monotonic() + 3
    while (actual := optics.execute_script(read_offset)) != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert actual == expected


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_element_scroll_uses_the_requested_axis(tmp_path, engine):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {
            "headless": True, "browser": engine, "viewport": {"width": 800, "height": 600},
        }}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "output"),
    })
    containers = ["pane", "visible", "clip", "viewport", "body-viewport",
                  "body-independent", "body-contained", "nested-axes", "body-inline-size",
                  "body-size", "body-root-inline-size", "body-root-size"]
    if engine == "chromium":
        # WebKit does not create a scrollable body for content-visibility: auto.
        containers.append("body-content-visibility")
    try:
        for container in containers:
            page, read_offset = _scroll_page(tmp_path, container)
            optics.launch_app(page)
            for forward, backward, offset in (("right", "left", [80, 0]), ("down", "up", [0, 80])):
                for move in (optics.scroll_from_element, optics.swipe_from_element):
                    move("css=#target", forward, "80")
                    _assert_scroll_offset(optics, read_offset, offset)
                    move("css=#target", backward, "80")
                    _assert_scroll_offset(optics, read_offset, [0, 0])
        _point_scroll_journey(optics, tmp_path)
    finally:
        optics.quit()


def _point_scroll_journey(optics, tmp_path):
    for container in ("pane", "viewport"):
        page, read_offset = _scroll_page(tmp_path, container)
        optics.launch_app(page)
        for forward, backward, offset, percentage_offset in (
            ("right", "left", [80, 0], [80, 0]),
            ("down", "up", [0, 80], [0, 60]),
        ):
            optics.swipe("100", "100", forward, "80")
            _assert_scroll_offset(optics, read_offset, offset)
            optics.swipe("100", "100", backward, "80")
            _assert_scroll_offset(optics, read_offset, [0, 0])
            optics.swipe_by_percentage("12", "16", forward, "10")
            _assert_scroll_offset(optics, read_offset, percentage_offset)
            optics.swipe_by_percentage("12", "16", backward, "10")
            _assert_scroll_offset(optics, read_offset, [0, 0])


@pytest.mark.parametrize(("framework", "extension"), [("pytest", "py"), ("robot", "robot")])
def test_generated_suite_clicks_the_second_locator(tmp_path, framework, extension):
    from optics_framework.helper.generate import generate_test_file

    if framework == "robot":
        pytest.importorskip("robot")
    page = tmp_path / "fallback.html"
    page.write_text("""<button id="actual" onclick="this.textContent='Signed in'">Continue</button>""")
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nLogin Test,Sign In\n")
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\ntarget,#stale\ntarget,#actual\n")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        f"Sign In,Launch App,{page.as_uri()},\n"
        "Sign In,Press Element,${target},\n"
        "Sign In,Assert Presence,Signed in,\n"
        "Sign In,Evaluate,${target},3\n"
        "Sign In,Close And Terminate App,,\n"
    )
    generate_test_file(str(tmp_path), framework=framework)
    suite = tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.{extension}"
    args = ["-q", "-o", "addopts="] if framework == "pytest" else ["--outputdir", str(tmp_path)]
    result = subprocess.run([sys.executable, "-m", framework, *args, str(suite)],
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def fixture_site():
    """The fixture pages over http://localhost, an origin a browser trusts with the clipboard as it trusts https."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(FIXTURE)))
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://localhost:{server.server_address[1]}"
    server.shutdown()


def _require_browser(name):
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await getattr(pw, name).launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if name == "chromium" and os.environ.get("CI"):
            raise
        pytest.skip(f"{name} is not installed for Playwright: {e}")


@pytest.mark.parametrize("browser", ["chromium", "webkit"])
@pytest.mark.parametrize("served", ["file", "http"])
def test_a_journey_reads_what_the_page_copied_and_pastes_what_it_set(tmp_path, fixture_site, browser, served):
    _require_browser(browser)
    page = (FIXTURE / "clipboard.html").as_uri() if served == "file" else f"{fixture_site}/clipboard.html"
    config = CONFIG.replace("headless: true\n", f"headless: true\n        browser: {browser}\n")
    project = _project(tmp_path, [
        f"Launch App,{page}",
        "Press Element,Copy code",
        "Assert Presence,Copied",
        "Get Clipboard Text,store_as=copied",
        "Assert Equality,${copied},REF-2026",
        "Set Clipboard Text,WELCOME2026",
        "Press Element,Paste",
        "Assert Presence,Pasted",
        "Assert Text,css=#code,WELCOME2026,2",
    ], config)

    assert run_project(project, use_printer=False) is True


COOKIE = "sid=c00kie-9b2e7a"
TICKET = "s3cret-ticket-4f1d"
SECRET_KEY = 'escaped-"key'
SECRET_VALUE = 'pässword-\\quoted'
SECRET_NUMBER = 763917452


class _Shop(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/network.html":
            self._send(200, "text/html", (FIXTURE / "network.html").read_bytes())
        elif route == "/api/orders":
            self._send_json(200, {"n": next(self.server.orders), "items": ["tea", "milk", "rice"]})
        elif route == "/api/fail":
            self._send_json(500, {"error": "boom"})
        elif route == "/api/legacy":
            self._send(200, "application/json; charset=iso-8859-1", '{"name": "café"}'.encode("iso-8859-1"))
        elif route == "/api/ordered/held":
            self.server.held.set()
            self.server.release.wait(10)
            self._send_json(200, {"kind": "held"})
        elif route == "/api/ordered/fast":
            self.server.held.wait(5)
            self._send_json(200, {"kind": "fast"})
        elif route == "/api/ordered/fresh":
            self._send_json(200, {"kind": "fresh"})
        elif route == "/api/tab":
            self._send_json(200, {"tab": urlsplit(self.path).query})
        elif route == "/api/release":
            self.server.release.set()
            self._send_json(200, {})
        elif route == "/api/deep/orders":
            self._send_json(200, {"query": urlsplit(self.path).query})
        elif route in (
            "/api/large", "/api/no-length", "/api/compressed", "/api/stream",
            "/api/gzip-json", "/api/br-json", "/api/chunked-json", "/api/binary",
        ):
            self._send_limited(route)
        elif route == "/api/null":
            self._send_json(200, None)
        elif route == "/api/private":
            self._send_json(200, {"data": [{SECRET_KEY: SECRET_VALUE}, SECRET_NUMBER]})
        elif route == "/api/slow":
            threading.Event().wait(0.5)
            self._send_json(200, {"n": 0, "items": []})
        else:
            self._send(404, "text/plain", b"")

    def _send_limited(self, route):
        if route == "/api/large":
            self._send(200, "text/plain", b"x" * 1_000_001)
        elif route == "/api/no-length":
            self._send(200, "text/plain", b"small", length=False)
        elif route == "/api/compressed":
            self._send(200, "text/plain", gzip.compress(b"x" * 1_000_001), encoding="gzip")
        elif route == "/api/gzip-json":
            self._send(200, "application/json", gzip.compress(b'{"n":1}'), encoding="gzip")
        elif route == "/api/br-json":
            # Brotli-encoded {"n":1}, without an optional encoder dependency.
            self._send(200, "application/json", bytes.fromhex("0b03807b226e223a317d03"), encoding="br")
        elif route == "/api/chunked-json":
            # HTTP/1.0 has no chunked encoding, so a browser would keep the chunk framing.
            self.protocol_version = "HTTP/1.1"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'7\r\n{"n":1}\r\n0\r\n\r\n')
        elif route == "/api/binary":
            self._send(200, 'application/octet-stream; name="dump.json"', b"null")
        elif route == "/api/stream":
            self._send(200, "text/event-stream", b"data: ready\n\n", length=False)
            self.server.release.wait(10)

    def _send_json(self, status, body):
        self._send(status, "application/json", json.dumps(body).encode())

    def _send(self, status, content_type, body, *, length=True, encoding=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length:
            self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Set-Cookie", COOKIE)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.orders = itertools.count(1)
    server.held = threading.Event()
    server.release = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.release.set()
    server.shutdown()
    server.server_close()
    thread.join()


def _report(project):
    suite = ElementTree.parse(pathlib.Path(project, "execution_output", "junit_output.xml")).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return suite


def test_a_journey_waits_for_the_response_that_a_press_causes(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load orders",
        # The page fetched /api/orders itself on arrival (n=1); only the press's request (n=2) counts.
        "Wait For Response,**/api/orders*,GET,200,path=$.n,condition=$ == 2,store_as=order",
        """Evaluate,${kept},'"n": 2' in '${order}'""",
        "Assert Equality,${kept},True",
        # A script can fire a request too: the press's response (n=3) is older than the script's (n=4).
        "Press Element,Load orders",
        "Execute Script,fetch('/api/orders')",
        "Wait For Response,**/api/orders*,path=$.n,condition=$ == 4",
        "Press Element,Load legacy",
        "Wait For Response,/api/legacy,path=$.name,condition=$ == 'café'",
        "Press Element,Load slow",
        "Assert Presence,Loaded slow",
        "Wait For Response,/api/slow,timeout=5",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=500,timeout=5",
    ])

    assert run_project(project, use_printer=False) is True


def _step(keyword, *params):
    row = io.StringIO()
    csv.writer(row).writerow([keyword, *params])
    return row.getvalue().rstrip("\r\n")


def _failure(project):
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    return failure.get("message", "")


def test_wait_filters_the_status_and_method_and_reports_the_response_seen(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,POST,status=200,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No POST 200 response to '/api/fail' came within 1s" in failure
    assert f"GET 500 {shop}/api/fail" in failure


def test_a_secret_in_a_response_never_reaches_the_report(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load my orders",
        "Press Element,Load orders",
        "Wait For Response,/api/orders,path=$.n,store_as=mine",
        "Evaluate,${leaked},'c00kie' in '${mine}'",
        "Assert Equality,${leaked},False",
        "Wait For Response,/never,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    report = pathlib.Path(project, "execution_output", "junit_output.xml").read_text(encoding="utf-8")
    failure = _report(project).find("testcase/failure")
    assert f"GET 200 {shop}/api/orders" in failure.get("message", "")
    assert TICKET not in report
    assert COOKIE not in report


def test_consecutive_waits_claim_each_response_in_completion_order(tmp_path, shop):
    fetch_pair = """
        window.heldOrder = fetch('/api/ordered/held').then(response => response.text());
        return fetch('/api/ordered/fast').then(response => response.text()).then(() => fetch('/api/release'));
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", fetch_pair),
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fast'",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'held'",
        "Wait For Response,/api/ordered/,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/ordered/' came within 1s" in _failure(project)


def test_enter_text_invalidates_a_request_still_in_flight(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "window.heldOrder = fetch('/api/ordered/held').then(response => response.text()); return true;"),
        "Enter Text,Search,tea",
        "Assert Presence,Loaded fresh",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fresh'",
    ])
    assert run_project(project, use_printer=False) is True


def test_background_responses_cannot_satisfy_an_active_page_wait(tmp_path, shop):
    open_tab = "window.other = window.open('/network.html?background'); return true;"
    fetch_in_both_tabs = """
        await other.fetch('/api/tab?background').then(response => response.text());
        await fetch('/api/tab?active').then(response => response.text());
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "document.title = 'Active orders';"),
        _step("Execute Script", open_tab),
        "Assert Presence,Orders feed",
        "Switch Window,Active orders",
        _step("Execute Script", f"async () => {{ {fetch_in_both_tabs} }}"),
        "Wait For Response,/api/tab,path=$.tab,condition=$ == 'active'",
        "Wait For Response,/api/tab,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/tab' came within 1s" in _failure(project)


def test_url_globs_include_the_query_and_respect_path_boundaries(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/*/orders?mode=full,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"GET 200 {shop}/api/deep/orders" in _failure(project)

    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders?mode=*,path=$.query,condition=$ == 'mode=full'",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"No response to '{shop}/**/orders' came within 1s" in _failure(project)


def test_oversized_responses_keep_only_metadata_whether_compressed_or_not(tmp_path, shop):
    script = """
        async () => {
            for (const url of ['/api/large', '/api/compressed']) {
                await fetch(url).then(response => response.arrayBuffer());
            }
        }
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", script),
        "Wait For Response,/api/large,status=200,store_as=large",
        """Evaluate,${large_skipped},'"reason": "too large"' in '${large}'""",
        "Assert Equality,${large_skipped},True",
        "Wait For Response,/api/compressed,status=200,store_as=compressed",
        """Evaluate,${compressed_skipped},'"reason": "too large"' in '${compressed}'""",
        "Assert Equality,${compressed_skipped},True",
    ])
    assert run_project(project, use_printer=False) is True


def test_an_open_stream_times_out_while_page_requests_still_complete(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "async () => { await fetch('/api/stream'); await fetch('/api/orders'); }"),
        "Wait For Response,/api/orders,path=$.n,condition=$ == 2,timeout=3",
        "Wait For Response,/api/stream,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No response to '/api/stream' came within 1s" in failure
    assert "streaming response" in failure


def test_a_failed_response_condition_redacts_nested_keys_strings_and_numbers(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Enter Text", "Search", "@:" + SECRET_KEY),
        _step("Enter Text", "Search", "@:" + SECRET_VALUE),
        _step("Enter Text", "Search", "@:" + str(SECRET_NUMBER)),
        _step("Execute Script", "fetch('/api/private').then(response => response.text())"),
        "Wait For Response,/api/private,path=$.data,condition=len($) == 2,store_as=private_response",
        _step("Execute Script", "fetch('/api/private').then(response => response.text())"),
        "Wait For Response,/api/private,path=$.data,condition=len($) == 3",
    ])
    assert run_project(project, use_printer=False) is False
    assert "the value is [{\"****\": \"****\"}, ****]" in _failure(project)
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    for secret in (SECRET_KEY, SECRET_VALUE, str(SECRET_NUMBER)):
        assert secret not in report
        assert json.dumps(secret, ensure_ascii=False)[1:-1] not in report


@pytest.fixture
def orders_sdk(tmp_path, shop):
    sdk = Optics()
    sdk.setup(config=CONFIG, execution_output_path_param=str(tmp_path))
    try:
        sdk.launch_app(f"{shop}/network.html")
        yield sdk
    finally:
        sdk.quit()


def test_sdk_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk):
    orders_sdk.execute_script("fetch('/api/null')")
    captured = orders_sdk.wait_for_response("/api/null", path="$")
    assert captured["body"] is None
    assert "reason" not in captured

    orders_sdk.execute_script("fetch('/api/compressed')")
    with pytest.raises(OpticsError, match="too large") as caught:
        orders_sdk.wait_for_response("/api/compressed", path="$")
    assert caught.value.code == Code.E0401


def _assert_private_error(error, code, secret):
    assert error.code == code
    assert secret not in str(error)
    assert secret not in "".join(traceback.format_exception(error))
    for chained in (error.__cause__, error.__context__):
        if chained is not None:
            assert secret not in str(chained)


def test_sdk_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk):
    secret = "privateOperator"
    orders_sdk.enter_text("Search", "@:" + secret)
    orders_sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        orders_sdk.wait_for_response("/api/fail", path=f"`{secret}`")
    _assert_private_error(caught.value, Code.E0403, secret)


def test_sdk_failed_conversion_keeps_the_matched_value_private(orders_sdk):
    secret = "boom"
    orders_sdk.enter_text("Search", "@:" + secret)
    orders_sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        orders_sdk.wait_for_response("/api/fail", path="$.error", condition="int($) > 0")
    _assert_private_error(caught.value, Code.E0403, secret)

    orders_sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as refused:
        orders_sdk.wait_for_response("/api/fail", path="$.error", condition="$.upper()")
    _assert_private_error(refused.value, Code.E0406, secret)


@pytest.mark.parametrize("url,path,condition,code", [
    ("", "$", None, Code.E0403),
    ("  ", "$", None, Code.E0403),
    ("/api/fail", "$.", None, Code.E0403),
    ("/api/fail", "$", "$ ==", Code.E0403),
    ("/api/fail", "$", "unknown > 0", Code.E0403),
    ("/api/fail", "$", "len()", Code.E0403),
    ("/api/fail", "$", "$.upper()", Code.E0406),
])
def test_invalid_wait_leaves_matching_response_available(orders_sdk, url, path, condition, code):
    orders_sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        orders_sdk.wait_for_response(url, path=path, condition=condition)
    assert caught.value.code == code
    assert orders_sdk.wait_for_response("/api/fail", path="$.error")["body"] == {"error": "boom"}


def test_binary_media_type_ignores_filename_parameter(orders_sdk):
    orders_sdk.execute_script("fetch('/api/binary')")
    assert orders_sdk.wait_for_response("/api/binary")["reason"] == "binary"


@pytest.mark.parametrize("route,expected", [
    ("/api/gzip-json", {"n": 1}),
    ("/api/br-json", {"n": 1}),
    ("/api/chunked-json", {"n": 1}),
    ("/api/no-length", "small"),
    ("/api/compressed", "too large"),
])
def test_decoded_size_controls_response_capture(orders_sdk, route, expected):
    orders_sdk.execute_script(f"fetch('{route}').then(r => r.arrayBuffer()).then(() => true)")
    response = orders_sdk.wait_for_response(route)
    assert response["status"] == 200
    assert response.get("reason", response["body"]) == expected


def test_sdk_wait_before_launch_reports_missing_page(tmp_path):
    sdk = Optics()
    sdk.setup(config=CONFIG, execution_output_path_param=str(tmp_path))
    try:
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders")
        assert caught.value.code == Code.E0102
    finally:
        sdk.quit()
