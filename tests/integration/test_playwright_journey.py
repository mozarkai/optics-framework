"""Web journeys against a local fixture site in headless Playwright browsers."""

import asyncio
import gzip
import itertools
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET  # nosec B405
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest
import yaml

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


def test_a_missing_css_element_fails_the_run(tmp_path):
    project = _project(tmp_path, ["Assert Presence,#not-on-the-page,2"])
    assert run_project(project, use_printer=False) is False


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


def test_typing_into_a_caption_reaches_the_field_it_names(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'fields.html').as_uri()}",
        "Enter Text,Mobile Number,9876543210",
        "Enter Text,text=First Name,John",
        "Enter Text,Last Name,Doe",
        "Assert Presence,text=9876543210/John/Doe,2",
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


async def _core_session(client, page):
    started = await client.call_tool(
        "start_session",
        {"driver": "playwright", "app": (FIXTURE / page).as_uri(), "capabilities": {"headless": True}},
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


async def test_mcp_selects_an_option_of_a_native_list():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html")
        try:
            chosen = await client.call_tool(
                "run_keyword", {"keyword": "select_dropdown_option", "params": {"element": "css=#size", "option": "Large"}},
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '= "Large"' in chosen.content[0].text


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


def test_a_journey_moves_between_windows(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Open help",
        "Switch Window,help",
        "Assert Presence,Ask a question",
        "Close Window",
        "Assert Presence,Open help",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ])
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


COOKIE = "sid=c00kie-9b2e7a"
TICKET = "s3cret-ticket-4f1d"
TEXT_SECRET = "pässword-9f2"
PIN_SECRET = "73918246"


class _Shop(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parts = urlsplit(self.path)
        static = {
            "/network.html": (200, "text/html", (FIXTURE / "network.html").read_bytes(), None),
            "/next.html": (
                200,
                "text/html",
                b"<!doctype html><html><body><h1>Next fixture</h1>"
                b"<button onclick=\"fetch('/api/temp')\">Fetch temp</button></body></html>",
                None,
            ),
            "/api/legacy": (200, "application/json; charset=iso-8859-1", '{"name": "café"}'.encode("iso-8859-1"), None),
            "/api/binary": (200, "application/octet-stream", b"\x89PNG\r\n\x1a\n\x00\x01", None),
            "/api/deep": (200, "application/json", b"[" * 10_000 + b"]" * 10_000, None),
            "/api/large": (200, "application/json", json.dumps({"blob": "x" * 1_100_000}).encode(), None),
            "/api/compressed": (
                200,
                "application/json",
                gzip.compress(json.dumps({"blob": "y" * 1_100_000}).encode()),
                {"Content-Encoding": "gzip"},
            ),
            "/api/html": (200, "text/html", b"<html><body><p>Not JSON</p></body></html>", None),
        }
        if parts.path in static:
            status, ctype, body, extra = static[parts.path]
            self._send(status, ctype, body, extra_headers=extra)
            return
        dynamic = {
            "/api/orders": lambda: self._send_json(
                200,
                {"n": next(self.server.orders), "items": ["tea", "milk", "rice"]},
                extra_headers={"X-Source": "fixture", "X-Trace-Id": "trace-1"},
            ),
            "/api/temp": lambda: self._send_json(200, {"temp": True}),
            "/api/concurrent": lambda: self._handle_concurrent(parts.query),
            "/api/redirect": self._handle_redirect,
            "/api/redirect/final": lambda: self._send_json(200, {"final": True}),
            "/api/v2/items/42": lambda: self._send_json(200, {"id": 42}),
            "/api/fail": lambda: self._send_json(500, {"error": "boom"}),
            "/api/secret": lambda: self._send_json(
                200,
                {"owner": TEXT_SECRET, "pin": int(PIN_SECRET)},
                extra_headers={
                    "X-Secret": TEXT_SECRET,
                    "X-Api-Key": "unregistered-api-key-987",
                    "Authorization": "Bearer live-bearer-token-555",
                    "Proxy-Authorization": "Basic proxy-creds-777",
                    "WWW-Authenticate": "Bearer realm=\"secret-realm\"",
                    "X-Public": "visible-header-value",
                },
            ),
            "/api/empty": self._handle_empty,
            "/api/binary-stream": self._handle_binary_stream,
            "/api/slow": self._handle_slow,
            "/api/stream": self._handle_stream,
        }
        handler = dynamic.get(parts.path)
        if handler is not None:
            handler()
        else:
            self._send(404, "text/plain", b"")

    def _handle_concurrent(self, query: str) -> None:
        if "seq=first" in query:
            self.server.stop.wait(0.3)
            self._send_json(200, {"order": 1, "kind": "first"})
        else:
            self._send_json(200, {"order": 2, "kind": "second"})

    def _handle_redirect(self) -> None:
        self.send_response(302)
        self.send_header("Location", "/api/redirect/final")
        self.send_header("Content-Length", "0")
        self.send_header("Set-Cookie", COOKIE)
        self.end_headers()

    def _handle_empty(self) -> None:
        self.send_response(204)
        self.send_header("Set-Cookie", COOKIE)
        self.end_headers()

    def _handle_binary_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"\x89PNG\r\n\x1a\n\x00\x01")
        self.close_connection = True

    def _handle_slow(self) -> None:
        self.server.stop.wait(0.5)
        self._send_json(200, {"n": 0, "items": []})

    def _handle_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(b"data: ping\n\n")
        self.wfile.flush()
        self.server.stop.wait(10)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        if urlsplit(self.path).path == "/api/orders":
            self._send_json(201, {"created": True})
        else:
            self._send(404, "text/plain", b"")

    def _send_json(self, status, body, extra_headers=None):
        self._send(status, "application/json", json.dumps(body).encode(), extra_headers=extra_headers)

    def _send(self, status, content_type, body, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", COOKIE)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.orders = itertools.count(1)
    server.stop = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.stop.set()
    server.shutdown()
    server.server_close()
    thread.join()


def _report(project):
    suite = ET.parse(pathlib.Path(project, "execution_output", "junit_output.xml")).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return suite


def test_a_journey_waits_for_the_response_that_a_press_causes(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load orders",
        # The page fetched /api/orders itself on arrival (n=1); only the press's request (n=2) counts.
        'Wait For Response,**/api/orders*,GET,200,"headers=x-source: fixture\nx-trace-id",path=$.n,condition=$ == 2,store_as=order',
        """Evaluate,${kept},'"n": 2' in '${order}'""",
        "Assert Equality,${kept},True",
        """Evaluate,${cookie_masked},'"set-cookie": "***"' in '${order}'""",
        "Assert Equality,${cookie_masked},True",
        # A script can fire a request too: the press's response (n=3) is older than the script's (n=4).
        "Press Element,Load orders",
        "Execute Script,fetch('/api/orders')",
        "Wait For Response,**/api/orders*,headers=content-type: application/json,path=$.n,condition=$ == 4",
        # Method and status filtering on POST, plus glob rules (* stops at /, ** crosses /, query string included).
        "Press Element,Create order",
        "Wait For Response,/api/orders,POST,201,path=$.created,condition=$ is True",
        "Press Element,Load my orders",
        f"Wait For Response,{shop}/api/orders?ticket=*,path=$.n,condition=$ == 5",
        "Press Element,Load item",
        f"Wait For Response,{shop}/api/**/42,path=$.id,condition=$ == 42",
        # Legacy latin-1 response and slow response after a reading Assert Presence step, plus blank timeout default.
        "Press Element,Load legacy",
        "Wait For Response,/api/legacy,path=$.name,condition=$ == 'café'",
        "Press Element,Load slow",
        "Assert Presence,Loaded slow",
        "Wait For Response,/api/slow,timeout=5",
        "Press Element,Load slow",
        "Wait For Response,/api/slow,timeout=",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=500,timeout=5",
        # Concurrent requests where the second finishes first still claim in start-sequence order.
        "Press Element,Load concurrent",
        "Wait For Response,/api/concurrent,path=$.order,condition=$ == 1",
        "Wait For Response,/api/concurrent,path=$.order,condition=$ == 2",
        # Redirects skip intermediate 302 when status is omitted, or claim 302 when requested.
        "Press Element,Load redirect",
        "Wait For Response,/api/redirect,path=$.final,condition=$ is True",
        "Press Element,Load redirect",
        "Wait For Response,/api/redirect,status=302",
    ])

    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize(("trigger", "step", "code", "message"), [
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=200,timeout=1",
        "E0401",
        "No 200 response to '/api/fail' came within 1s; other responses: GET 200 {shop}/api/orders, GET 500 {shop}/api/fail.",
        id="a response with another status never matches",
    ),
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,POST,timeout=1",
        "E0401",
        "No POST response to '/api/fail' came within 1s",
        id="a response to another method never matches",
    ),
    pytest.param(
        "Press Element,Load item",
        "Wait For Response,{shop}/api/*/42,timeout=1",
        "E0401",
        "No response to '{shop}/api/*/42' came within 1s",
        id="single star does not cross slash",
    ),
    pytest.param(
        "Press Element,Load orders",
        "Wait For Response,/api/orders,headers=x-source: other",
        "E0401",
        "Response header 'x-source' was 'fixture', expected 'other'",
        id="a header value mismatch",
    ),
    pytest.param(
        "Press Element,Load orders",
        "Wait For Response,/api/orders,headers=x-missing",
        "E0401",
        "Response header 'x-missing' was not present",
        id="a missing header",
    ),
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,path=$.error,condition=len($) > 9",
        "E0401",
        "The response failed 'len($) > 9' at JSONPath '$.error': the value is \"boom\"",
        id="a condition the value fails",
    ),
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,path=$.reason",
        "E0401",
        "JSONPath '$.reason' found no match in the response body",
        id="a path the body lacks",
    ),
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,condition=$ == 1",
        "E0403",
        "condition needs a path",
        id="a condition without a path",
    ),
    pytest.param(
        "Press Element,Load broken",
        "Wait For Response,/api/fail,path=$.error[",
        "E0403",
        "'$.error[' is not a valid JSONPath",
        id="a path that is not JSONPath",
    ),
    pytest.param(
        "Press Element,Open stream",
        "Wait For Response,/api/stream,timeout=1",
        "E0401",
        "streaming response (server-sent events) is never delivered",
        id="an open SSE stream never hangs or delivers",
    ),
])
def test_a_response_that_does_not_fit_fails_the_step_and_names_what_came(tmp_path, shop, trigger, step, code, message):
    project = _project(tmp_path, [f"Launch App,{shop}/network.html", trigger, step.format(shop=shop)])

    assert run_project(project, use_printer=False) is False
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == code
    assert message.format(shop=shop) in failure.get("message", "")


@pytest.mark.parametrize(("step", "secret"), [
    pytest.param("Wait For Response,/api/secret,path=$.owner,condition=$ == 'other'", TEXT_SECRET, id="non-ascii text secret in condition"),
    pytest.param("Wait For Response,/api/secret,path=$.pin,condition=$ == 0", PIN_SECRET, id="numeric secret in condition"),
    pytest.param("Wait For Response,/api/secret,headers=x-secret: other", TEXT_SECRET, id="secret in response header"),
])
def test_a_secret_in_a_response_never_reaches_the_report(tmp_path, shop, step, secret):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        f"Enter Text,Secret note,@:{secret}",
        "Press Element,Load my orders",
        "Press Element,Load secret",
        step,
    ])

    assert run_project(project, use_printer=False) is False
    report = pathlib.Path(project, "execution_output", "junit_output.xml").read_text(encoding="utf-8")
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    assert secret not in report
    assert TICKET not in report
    assert COOKIE not in report


def test_a_secret_query_and_cookie_stay_out_of_timeout_reports(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load my orders",
        "Press Element,Load orders",
        "Wait For Response,/api/orders,path=$.n,store_as=mine",
        "Evaluate,${leaked},'c00kie' in '${mine}' or 's3cret-ticket' in '${mine}'",
        "Assert Equality,${leaked},False",
        "Wait For Response,/never,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    report = pathlib.Path(project, "execution_output", "junit_output.xml").read_text(encoding="utf-8")
    failure = _report(project).find("testcase/failure")
    assert f"GET 200 {shop}/api/orders" in failure.get("message", "")
    assert TICKET not in report
    assert COOKIE not in report


@pytest.mark.parametrize("cutoff_step", [
    pytest.param("Enter Text,Secret note,hello", id="enter text advances cutoff"),
    pytest.param("Scroll,down", id="scroll advances cutoff"),
    pytest.param("Upload File,Attachment,{upload}", id="upload files advances cutoff"),
])
def test_action_keywords_advance_the_network_cutoff(tmp_path, shop, cutoff_step):
    upload = tmp_path / "note.txt"
    upload.write_text("attachment", encoding="utf-8")
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load orders",
        cutoff_step.format(upload=upload.as_posix()),
        "Wait For Response,/api/orders,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"


def test_go_back_advances_the_network_cutoff(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Next page",
        "Assert Presence,Next fixture",
        "Press Element,Fetch temp",
        "Wait For Response,/api/temp,timeout=2",
        "Press Element,Fetch temp",
        "Go Back",
        "Wait For Response,/api/temp,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    assert "No response to '/api/temp'" in failure.get("message", "")


def test_sdk_response_consumption_bodies_headers_validation_and_secret_errors(shop):
    optics = Optics(config=yaml.safe_load(CONFIG))
    try:
        optics.launch_app(f"{shop}/network.html")
        # Natural secret registration in session via @: prefix.
        optics.enter_text("Secret note", f"@:{TEXT_SECRET}")
        optics.enter_text("Secret note", f"@:{PIN_SECRET}")

        # Failed header, JSONPath, and condition assertions do not consume the response.
        optics.press_element("Load orders")
        with pytest.raises(OpticsError) as hdr_err:
            optics.wait_for_response("/api/orders", headers={"x-source": "wrong"})
        assert hdr_err.value.code == Code.E0401

        with pytest.raises(OpticsError) as path_err:
            optics.wait_for_response("/api/orders", path="$.missing")
        assert path_err.value.code == Code.E0401

        with pytest.raises(OpticsError) as cond_err:
            optics.wait_for_response("/api/orders", path="$.n", condition="$ == 999")
        assert cond_err.value.code == Code.E0401

        # The exact same response is still unconsumed and satisfies valid dict headers + wildcards.
        kept = optics.wait_for_response(
            "/api/orders",
            headers={"x-source": "fixture", "x-trace-id": "trace-*"},
            path="$.n",
            condition="$ == 2",
            timeout=2,
        )
        assert kept["body"]["n"] == 2
        assert kept["headers"]["set-cookie"] == "***"

        # Now it is consumed, so waiting again times out cleanly.
        with pytest.raises(OpticsError) as empty_err:
            optics.wait_for_response("/api/orders", timeout=0.2)
        assert empty_err.value.code == Code.E0401

        # Header wildcard matches MIME type before parameters (; charset=...).
        optics.press_element("Load legacy")
        legacy = optics.wait_for_response("/api/legacy", headers={"content-type": "*/json"}, timeout=2)
        assert legacy["body"]["name"] == "café"

        # Returned URL strips query tokens while still matching query globs.
        optics.press_element("Load my orders")
        queried = optics.wait_for_response(f"{shop}/api/orders?ticket=*", timeout=2)
        assert queried["url"] == f"{shop}/api/orders"
        assert TICKET not in json.dumps(queried, ensure_ascii=False)

        # Set-Cookie mismatch never echoes expected secret cookie value.
        cookie_guess = "session=secret-cookie-value"
        optics.press_element("Load orders")
        with pytest.raises(OpticsError) as cookie_err:
            optics.wait_for_response("/api/orders", headers={"set-cookie": cookie_guess})
        assert cookie_guess not in str(cookie_err.value)
        assert cookie_guess not in json.dumps(cookie_err.value.to_payload(), ensure_ascii=False)

        # Credential-bearing headers mask both actual and expected token values in E0401 errors.
        optics.press_element("Load secret")
        key_guess = "expected-api-key-000"
        with pytest.raises(OpticsError) as api_key_err:
            optics.wait_for_response("/api/secret", headers={"x-api-key": key_guess})
        assert api_key_err.value.code == Code.E0401
        assert "unregistered-api-key-987" not in str(api_key_err.value)
        assert "unregistered-api-key-987" not in json.dumps(api_key_err.value.to_payload(), ensure_ascii=False)
        assert key_guess not in str(api_key_err.value)
        assert key_guess not in json.dumps(api_key_err.value.to_payload(), ensure_ascii=False)

        # Timeout, pattern, and condition errors mask registered secrets in str() and to_payload().
        with pytest.raises(OpticsError) as cond_secret_err:
            optics.wait_for_response("/api/secret", path="$.owner", condition=f"$ == '{TEXT_SECRET}' and False")
        assert TEXT_SECRET not in str(cond_secret_err.value)
        assert TEXT_SECRET not in json.dumps(cond_secret_err.value.to_payload(), ensure_ascii=False)

        # Returned response dictionary and serialized payload mask credential headers while keeping non-sensitive ones.
        secret_resp = optics.wait_for_response("/api/secret", timeout=2)
        for cred_header in ("set-cookie", "authorization", "proxy-authorization", "www-authenticate", "x-api-key", "x-secret"):
            assert secret_resp["headers"][cred_header] == "***"
        assert secret_resp["headers"]["x-public"] == "visible-header-value"
        serialized_headers = json.dumps(secret_resp["headers"], ensure_ascii=False)
        for token in (
            COOKIE,
            TEXT_SECRET,
            "unregistered-api-key-987",
            "live-bearer-token-555",
            "proxy-creds-777",
            "secret-realm",
        ):
            assert token not in serialized_headers

        with pytest.raises(OpticsError) as url_secret_err:
            optics.wait_for_response(f"/never/{TEXT_SECRET}", timeout=0.1)
        assert TEXT_SECRET not in str(url_secret_err.value)
        assert TEXT_SECRET not in json.dumps(url_secret_err.value.to_payload(), ensure_ascii=False)

        # Empty, binary, deeply nested JSON fallback, oversized, compressed oversized, and non-JSON HTML body handling.
        optics.execute_script("fetch('/api/empty')")
        empty_resp = optics.wait_for_response("/api/empty", status=204, timeout=2)
        assert empty_resp["body"] is None
        assert empty_resp["reason"] == "empty"

        optics.execute_script("fetch('/api/binary')")
        bin_resp = optics.wait_for_response("/api/binary", timeout=2)
        assert bin_resp["body"] is None
        assert bin_resp["reason"] == "binary"

        optics.execute_script("fetch('/api/binary-stream')")
        bin_stream_resp = optics.wait_for_response("/api/binary-stream", timeout=2)
        assert bin_stream_resp["body"] is None
        assert bin_stream_resp["reason"] == "binary"

        optics.execute_script("fetch('/api/deep')")
        deep_resp = optics.wait_for_response("/api/deep", timeout=2)
        assert isinstance(deep_resp["body"], str)
        assert deep_resp["body"].startswith("[[[[")

        optics.execute_script("fetch('/api/large')")
        large_resp = optics.wait_for_response("/api/large", timeout=2)
        assert large_resp["body"] is None
        assert large_resp["reason"] == "too large"

        optics.execute_script("fetch('/api/compressed')")
        gzip_resp = optics.wait_for_response("/api/compressed", timeout=2)
        assert gzip_resp["body"] is None
        assert gzip_resp["reason"] == "too large"

        optics.execute_script("fetch('/api/html')")
        with pytest.raises(OpticsError) as html_err:
            optics.wait_for_response("/api/html", path="$.n", timeout=2)
        assert html_err.value.code == Code.E0401
        assert "not parsed JSON" in str(html_err.value)

        # Invalid non-string, float status, overflow, and invalid header parameters raise E0403.
        for bad_call in (
            lambda: optics.wait_for_response(123),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", method=123),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", path=123),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", condition=123),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", headers=123),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", status=200.0),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", status="200.0"),
            lambda: optics.wait_for_response("/api/orders", status=200.5),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", status=float("inf")),  # type: ignore[arg-type]
            lambda: optics.wait_for_response("/api/orders", timeout=float("inf")),
            lambda: optics.wait_for_response("/api/orders", timeout=-1),
            lambda: optics.wait_for_response("/api/orders", status=99),
        ):
            with pytest.raises(OpticsError) as val_err:
                bad_call()
            assert val_err.value.code == Code.E0403

        # Re-launching after clear() keeps monotonic capture working cleanly.
        optics.close_and_terminate_app()
        optics.launch_app(f"{shop}/network.html")
        optics.press_element("Load orders")
        restarted = optics.wait_for_response("/api/orders", timeout=2)
        assert restarted["status"] == 200
    finally:
        optics.quit()
