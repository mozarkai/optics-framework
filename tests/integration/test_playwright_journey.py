"""Web journeys against a local fixture site in headless Playwright browsers."""

import asyncio
import contextlib
import functools
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.helper.execute import run_project  # noqa: E402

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


def _project(tmp_path, steps, config=CONFIG):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{STORE_URL}",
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


def test_a_failed_step_leaves_the_screen_elements(tmp_path):
    project = _project(tmp_path, ["Press Element,#not-on-the-page"])

    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [f["step"] for f in failures] == ["Press Element (#not-on-the-page)"]
    assert any(e.get("label") == "Sign in" for e in failures[0]["elements"])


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
    assert {entry["keyword"] for entry in before} - names == {"force_terminate_app"}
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
