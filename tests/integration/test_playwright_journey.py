"""Web journeys against a local fixture site in headless Playwright browsers."""

import asyncio
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
from contextlib import ExitStack
from html import escape
from threading import Event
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


@pytest.fixture
def text_press_page(tmp_path, monkeypatch):
    from optics_framework.common.factories import TextFactory
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.text_interface import TextInterface

    class ScreenOCR(TextInterface):
        SUPPORTS_OCR_RACE = True

        def __init__(self):
            self.started, self.ready, self.finished = Event(), Event(), Event()
            self.ready.set()
            self.reads = 0

        def detect_text(self, frame):
            self.reads += 1
            self.started.set()
            self.ready.wait(timeout=8)
            self.finished.set()
            if tuple(frame[18, 18]) == (0, 0, 255):
                box = [(16, 16), (120, 16), (120, 56), (16, 56)]
                return "Pay now", [(box, "Pay now", 1.0)]
            return "", []

    models = []

    def create_model(_):
        ocr = ScreenOCR()
        models.append(ocr)
        return InstanceFallback([ocr])

    monkeypatch.setattr(TextFactory, "get_driver", create_model)

    page = tmp_path / "race.html"
    page.write_text('''<!doctype html>
<title>Canvas payment</title>
<body style="margin:0">
<canvas id="pay" width="180" height="80" style="display:block"></canvas>
<button id="continue" onclick="record('continue')">Continue</button>
<button id="dom-pay" onclick="record('dom')" hidden>Pay now</button>
<output id="clicks">ready</output>
<script>
const pad = document.querySelector('#pay');
const clicks = document.querySelector('#clicks');
function record(target) { clicks.textContent += ' ' + target; }
pad.onclick = () => record('canvas');
const paint = pad.getContext('2d');
function drawPay() {
    paint.fillStyle = 'red'; paint.fillRect(10, 10, 120, 50);
    paint.font = '24px Arial'; paint.fillStyle = 'white'; paint.fillText('Pay now', 24, 45);
}
function clearPay() { paint.clearRect(0, 0, pad.width, pad.height); }
drawPay();
function showPay() { document.querySelector('#dom-pay').hidden = false; }
function movePay() {
    pad.style.marginTop = '100px';
    showPay();
}
</script>
''', encoding="utf-8")
    return page.as_uri(), models


@pytest.fixture
def open_text_press(tmp_path, text_press_page):
    from optics_framework import Optics

    url, models = text_press_page
    with ExitStack() as sessions:
        def open_session(*, parallel=True, save_captures=False):
            optics = sessions.enter_context(Optics())
            config = CONFIG.replace("  - playwright_page_source:\n      enabled: true\n", "")
            config += "text_detection:\n  - rapidocr: {enabled: true}\n"
            if not save_captures:
                config += "save_captures: false\n"
            if not parallel:
                config += "parallel_text_lookup: false\n"
            optics.setup(config, execution_output_path_param=str(tmp_path / f"output-{len(models)}"))
            optics.launch_app(url)
            return optics, models[-1]

        try:
            yield open_session
        finally:
            for ocr in models:
                ocr.ready.set()


@pytest.fixture
def text_press(open_text_press):
    return open_text_press()


def test_a_fast_dom_press_skips_ocr_and_a_canvas_press_beats_the_browser_timeout(text_press):
    from time import monotonic

    optics, ocr = text_press
    optics.press_element("Continue")
    assert not ocr.started.is_set()

    started = monotonic()
    optics.press_element("Pay now")
    elapsed = monotonic() - started
    assert optics.get_text("css=#clicks") == "ready continue canvas"
    assert elapsed < 2.5, f"Canvas lookup took {elapsed:.2f}s with a 3s browser timeout"


def test_a_dom_press_can_finish_while_ocr_is_still_working(text_press, monkeypatch):
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    optics, ocr = text_press
    capture = PlaywrightScreenshot.capture_screenshot_bytes

    def reveal_after_capture(source):
        frame = capture(source)
        source.driver.run(source.driver.page.evaluate("showPay()"))
        return frame

    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", reveal_after_capture)
    ocr.ready.clear()
    optics.press_element("Pay now")
    assert ocr.started.wait(timeout=2)
    assert not ocr.finished.is_set()
    optics.press_element("Continue")
    ocr.ready.set()
    assert ocr.finished.wait(timeout=2)
    assert optics.get_text("css=#clicks") == "ready dom continue"


def test_a_canvas_match_is_discarded_if_its_screen_region_moves(text_press, monkeypatch):
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    optics, _ = text_press
    capture = PlaywrightScreenshot.capture_screenshot_bytes
    shots = 0

    def move_before_confirmation(source):
        nonlocal shots
        shots += 1
        if shots == 2:
            source.driver.run(source.driver.page.evaluate("movePay()"))
        return capture(source)

    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", move_before_confirmation)
    optics.press_element("Pay now")
    assert optics.get_text("css=#clicks") == "ready dom"


def test_a_dom_match_is_refreshed_when_ocr_confirmation_switches_tabs(text_press, monkeypatch):
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    optics, ocr = text_press
    driver = optics.action_keyword.driver.active_instance
    old = driver.page
    current = driver.run(old.context.new_page())
    driver.run(current.goto(old.url))
    driver.run(current.evaluate("document.title = 'New payment tab'; showPay()"))
    optics.switch_window("Canvas payment")
    ocr.ready.clear()
    locate_until = PlaywrightFindElement.locate_until

    def release_ocr_after_first_miss(source, element, index, stop_waiting=None):
        def start_then_release():
            ready = stop_waiting()
            ocr.ready.set()
            assert ocr.finished.wait(timeout=2)
            return ready

        return locate_until(source, element, index, start_then_release if stop_waiting else None)

    capture = PlaywrightScreenshot.capture_screenshot_bytes
    shots = 0

    def switch_on_confirmation(source):
        nonlocal shots
        shots += 1
        if shots == 2:
            optics.switch_window("New payment tab")
        frame = capture(source)
        if shots == 1:
            driver.run(old.evaluate("showPay()"))
        return frame

    monkeypatch.setattr(PlaywrightFindElement, "locate_until", release_ocr_after_first_miss)
    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", switch_on_confirmation)
    optics.press_element("Pay now")
    assert optics.get_text("css=#clicks") == "ready dom"
    assert driver.run(old.locator("#clicks").text_content()) == "ready"


@pytest.mark.parametrize("draw_later", [True, False], ids=["new-text", "unchanged"])
def test_an_early_ocr_miss_checks_the_latest_canvas(text_press, monkeypatch, draw_later):
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    optics, ocr = text_press
    driver = optics.action_keyword.driver.active_instance
    driver.run(driver.page.evaluate("clearPay()"))
    capture = PlaywrightScreenshot.capture_screenshot_bytes

    def capture_before_canvas_renders(source):
        frame = capture(source)
        driver.run(driver.page.evaluate("drawPay()"))
        return frame

    if draw_later:
        monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", capture_before_canvas_renders)
        optics.press_element("Pay now")
        assert optics.get_text("css=#clicks") == "ready canvas"
        assert ocr.reads == 2
    else:
        with pytest.raises(OpticsError) as failure:
            optics.press_element("Pay now")
        assert failure.value.code == Code.E0201
        assert optics.get_text("css=#clicks") == "ready"
        assert ocr.reads == 1


def test_a_lost_press_response_does_not_click_the_fallback(text_press, monkeypatch):
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.engines.drivers.playwright import Playwright

    optics, _ = text_press
    press = Playwright.press_coordinates

    def lose_response(driver, *args, **kwargs):
        press(driver, *args, **kwargs)
        raise TimeoutError("lost the response after sending the click")

    monkeypatch.setattr(Playwright, "press_coordinates", lose_response)
    with pytest.raises(OpticsError) as failure:
        optics.press_element(["Pay now", "Continue"])
    assert failure.value.code == Code.E0405
    assert optics.get_text("css=#clicks") == "ready canvas"


@pytest.mark.parametrize(("parallel", "save_captures"), [(False, False), (True, False), (True, True)],
                         ids=["opt-out", "saturated", "saturated-with-saved-captures"])
def test_ocr_fallback_captures_only_once_without_a_race_slot(open_text_press, monkeypatch, parallel, save_captures):
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    optics, _ = open_text_press(parallel=parallel, save_captures=save_captures)
    driver = optics.action_keyword.driver.active_instance
    other, other_ocr = open_text_press() if parallel else (None, None)
    other_driver = other.action_keyword.driver.active_instance if other is not None else None
    capture = PlaywrightScreenshot.capture_screenshot_bytes
    captures = []

    def track_captures(source):
        frame = capture(source)
        if source.driver is other_driver:
            source.driver.run(source.driver.page.evaluate("showPay()"))
        else:
            captures.append(source.driver)
            if save_captures and len(captures) == 1:
                driver.run(driver.page.evaluate("drawPay()"))
        return frame

    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", track_captures)
    if other is not None:
        other_ocr.ready.clear()
        other.press_element("Pay now")
        assert other_ocr.started.wait(timeout=2)

    if save_captures:
        optics.press_element("Continue")
        assert captures == [driver]
        captures.clear()
        driver.run(driver.page.evaluate("clearPay()"))
    optics.press_element("Pay now")
    assert captures == [driver] * (2 if save_captures else 1)
    assert optics.get_text("css=#clicks") == ("ready continue canvas" if save_captures else "ready canvas")
    if other is not None:
        assert not other_ocr.finished.is_set()
        assert other.get_text("css=#clicks") == "ready dom"


def test_served_canvas_press_uses_sequential_ocr(text_press_page, monkeypatch):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api
    from optics_framework.engines.elementsources.playwright_screenshot import PlaywrightScreenshot

    url, _ = text_press_page
    capture = PlaywrightScreenshot.capture_screenshot_bytes
    captures = []

    def track_capture(source):
        captures.append(source.driver)
        return capture(source)

    monkeypatch.setattr(PlaywrightScreenshot, "capture_screenshot_bytes", track_capture)
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True, "element_timeout_ms": 1500}}}],
            "elements_sources": ["playwright_find_element", "playwright_screenshot"],
            "text_detection": ["rapidocr"],
        })
        assert started.status_code == 200, started.text
        action = f"/v1/sessions/{started.json()['session_id']}/action"
        for keyword, value in (("Launch App", url), ("Press Element", "Pay now")):
            response = client.post(action, json={"mode": "keyword", "keyword": keyword, "params": [value]})
            assert response.status_code == 200, response.text
        read = client.post(action, json={"mode": "keyword", "keyword": "Get Text", "params": ["css=#clicks"]})
        assert read.status_code == 200, read.text
        assert read.json()["data"]["result"] == "ready canvas"
        assert len(captures) == 1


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
