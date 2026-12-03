"""Web journeys through a chromedriver WebDriver server against the local fixture site."""

import contextlib
import functools
import json
import pathlib
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET  # nosec B405
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("selenium")

from selenium.webdriver.common.selenium_manager import SeleniumManager  # noqa: E402

from optics_framework.helper.execute import run_project  # noqa: E402

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()
CAPABILITIES = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}

CONFIG = """\
driver_sources:
  - selenium:
      enabled: true
      url: {url}
      capabilities:
        browserName: chrome
        goog:chromeOptions:
          args: ["--headless=new"]
elements_sources:
  - selenium_find_element:
      enabled: true
  - selenium_page_source:
      enabled: true
  - selenium_screenshot:
      enabled: true
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Store
Shop,Journey
Suite Teardown,Close Store
"""

ELEMENTS = """\
Element_Name,Element_ID
password_field,css=#password
orders_link,css=#welcome a
"""


@pytest.fixture(scope="module")
def server_url():
    try:
        chromedriver = SeleniumManager().binary_paths(["--browser", "chrome", "--offline"])["driver_path"]
    except Exception as e:
        pytest.skip(f"chromedriver is not installed: {e}")
    if not chromedriver:
        pytest.skip("chromedriver is not installed")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [chromedriver, f"--port={port}", "--url-base=/wd/hub"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/wd/hub"
    finally:
        server.kill()
        server.wait()


def _project(tmp_path, server_url, steps):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{STORE_URL}",
        *(f"Journey,{step}" for step in steps),
        "Close Store,Close And Terminate App",
    ]
    files = {
        "config.yaml": CONFIG.format(url=server_url),
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": ELEMENTS,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


SIGN_IN_TO_ORDERS = [
    "Enter Text,${password_field},secret",
    "Press Element,Sign in",
    "Press Element,${orders_link}",
]


def test_suite_replays_a_sign_in_journey(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        "Enter Text,${password_field},secret",
        "Press Element,Sign in",
        "Assert Presence,Welcome",
        "Press Element,${orders_link}",
        "Assert Visibility,Your orders",
        "Go Back",
        "Assert Presence,Optics Store",
    ])
    assert run_project(project, use_printer=False) is True


def test_a_press_waits_for_content_rendered_after_a_click(tmp_path, server_url):
    project = _project(tmp_path, server_url, [*SIGN_IN_TO_ORDERS, "Assert Presence,Gift wrap"])
    assert run_project(project, use_printer=False) is True


def test_visibility_fails_for_an_element_its_parent_clips(tmp_path, server_url):
    project = _project(tmp_path, server_url, [*SIGN_IN_TO_ORDERS, "Assert Presence,Gift wrap", "Assert Visibility,Gift wrap,2"])
    assert run_project(project, use_printer=False) is False


def test_a_missing_element_fails_the_run(tmp_path, server_url):
    project = _project(tmp_path, server_url, ["Assert Presence,css=#not-on-the-page,2"])
    assert run_project(project, use_printer=False) is False


def test_a_failed_step_leaves_the_screen_elements(tmp_path, server_url):
    project = _project(tmp_path, server_url, ["Press Element,#not-on-the-page"])

    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [f["step"] for f in failures] == ["Press Element (#not-on-the-page)"]
    assert any(e.get("label") == "Sign in" for e in failures[0]["elements"])


def test_native_dropdown_fails_without_clicking_an_unrelated_button(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'state.html').as_uri()}",
        "Select Dropdown Option,css=#size,Large",
        "Assert Text,css=#size,Large,2",
        "Select Dropdown Option,css=#size,Size guide,1",
    ])

    assert run_project(project, use_printer=False) is False
    output = tmp_path / "execution_output"
    report = ET.parse(output / "junit_output.xml")  # nosec B314
    failure = report.find(".//kw[@name='Select Dropdown Option'][@status='FAIL']")
    assert failure is not None
    assert failure.get("code") == "E0201"
    failures = json.loads((output / "failed_steps_elements.json").read_text())
    assert any(element.get("label") == "Size guide" for element in failures[0]["elements"])


async def test_mcp_session_offers_unique_locators_for_the_suite(server_url, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session",
            {"driver": "selenium", "url": server_url, "capabilities": {**CAPABILITIES, "browserURL": STORE_URL}},
        )
        session_id = started.content[0].text.split()[1]
        try:
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            compact = json.loads(resource[0].text)
            locators = {el["label"]: el.get("loc") for el in compact}

            assert locators["Email"] == "css=#email"
            assert locators["Password"] == 'css=[data-testid="password"]'
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            full = json.loads(screen[0].text)["elements"]
            assert len(full) == len(compact)
            assert {el.get("loc") for el in full} == {el.get("loc") for el in compact}

            for element, text in ((locators["Email"], "ava@example.com"), (locators["Password"], "secret")):
                await client.call_tool("enter_text", {"session_id": session_id, "element": element, "text": text})
            await client.call_tool("press_element", {"session_id": session_id, "element": "Sign in"})
            await client.call_tool(
                "assert_presence", {"session_id": session_id, "elements": "Welcome, ava@example.com"}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


def test_a_journey_moves_between_windows(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Open help",
        "Switch Window,help",
        "Assert Presence,Ask a question",
        "Close Window",
        "Assert Presence,Open help",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ])
    assert run_project(project, use_printer=False) is True


def test_a_journey_uploads_a_file_through_its_field_label(tmp_path, server_url):
    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'tools.html').as_uri()}",
        "Upload File,Attachment,notes.txt",
        "Assert Presence,Attached: notes.txt",
    ])
    assert run_project(project, use_printer=False) is True


FRAMES = (FIXTURE / "frames.html").as_uri()


def test_a_suite_acts_inside_nested_iframes(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{FRAMES}",
        'Enter Text,css=input[aria-label="Card number"],4242',
        # The top document wins a text both it and a frame hold; frame= picks the frame's.
        "Press Element,Pay now",
        "Assert Presence,Top pay pressed,2",
        "Press Element,frame=#checkout >> Pay now",
        "Assert Presence,Paid with 4242,2",
        "Press Element,Accept terms",
        "Assert Presence,Terms accepted,2",
    ])
    assert run_project(project, use_printer=False) is True


def test_typing_follows_focus_into_the_iframe_that_holds_it(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{FRAMES}",
        'Press Element,css=input[aria-label="Card number"]',
        # A page-level step in between sends the driver back to the top document.
        "Assert Presence,Order summary",
        "Enter Text Using Keyboard,4242",
        "Press Element,frame=#checkout >> Pay now",
        "Assert Presence,Paid with 4242,2",
    ])
    assert run_project(project, use_printer=False) is True


@contextlib.contextmanager
def _driver_on(server_url, page, ready="Accept terms"):
    """A browser on frames.html once ``ready`` has loaded in its frames, closed afterwards even if it never loads."""
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK
    from optics_framework.engines.drivers import selenium_locator
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    driver = SeleniumDriver({"url": server_url, "capabilities": CAPABILITIES}, event_sdk=EventSDK(ConfigHandler(Config())))
    try:
        driver.launch_app(f"{FRAMES}{page}")
        assert selenium_locator.find(driver, ready, timeout_s=10) is not None
        yield driver
    finally:
        driver.terminate()


@pytest.mark.parametrize(("page", "shown", "hidden"), [
    ("?below", "Pay now", "Accept terms"),
    ("?clipped", "Card number", "Accept terms"),
], ids=["iframe_below_the_fold", "iframe_clipped_by_its_container"])
def test_an_element_its_iframe_does_not_show_is_present_but_not_on_screen(server_url, page, shown, hidden):
    from optics_framework.engines.drivers import selenium_locator
    from optics_framework.engines.elementsources.selenium_page_source import SeleniumPageSource

    with _driver_on(server_url, page) as driver:
        assert selenium_locator.check(driver, [hidden, shown], visible=True) == [False, True]
        assert selenium_locator.check(driver, [hidden]) == [True]
        rows = {}
        for row in SeleniumPageSource(driver=driver).get_interactive_elements(None):
            rows.setdefault(row["text"], row)  # the top document's comes first
    assert rows[hidden].get("offscreen") is True
    assert not rows[shown].get("offscreen")


def test_an_on_screen_frame_match_below_the_page_fold_does_not_hide_the_next_one(server_url):
    from optics_framework.engines.drivers import selenium_locator

    with _driver_on(server_url, "?tall&checkout=frame_twice.html", ready="Help") as driver:
        match = selenium_locator.find(driver, "Help", visible=True)
        box = selenium_locator.bbox(match)
        height = driver.require_webdriver().execute_script("return innerHeight")
    assert box is not None
    assert box[0][1] < height


def test_an_index_counts_the_matches_of_the_page_and_then_of_its_frames(server_url):
    from optics_framework.engines.drivers import selenium_locator

    with _driver_on(server_url, "") as driver:
        second = selenium_locator.find(driver, "Pay now", index=1)
        title = driver.require_webdriver().execute_script("return arguments[0].ownerDocument.title", second)
        total = selenium_locator.count(driver, "Pay now")
    assert title == "Checkout"
    assert total == 2


def test_a_hidden_iframe_holds_present_elements_that_never_count_as_on_screen(server_url):
    from optics_framework.engines.drivers import selenium_locator

    with _driver_on(server_url, "?hidden") as driver:
        assert selenium_locator.find(driver, "Card number") is not None
        assert selenium_locator.find(driver, "Card number", visible=True) is None
        assert selenium_locator.find(driver, "frame=#checkout >> Card number") is not None
        assert selenium_locator.find(driver, "frame=#checkout >> Card number", visible=True) is None


def test_a_page_level_action_after_a_framed_match_runs_in_the_top_document(server_url):
    from optics_framework.engines.drivers import selenium_locator

    with _driver_on(server_url, "") as driver:
        assert selenium_locator.find(driver, "Accept terms") is not None
        assert driver.execute_script("return document.title") == "Frames"
        assert driver.frame_path == ()


def test_both_page_sources_hold_each_frame_as_elements_whose_markup_never_reads_as_text(server_url):
    from lxml import etree

    from optics_framework.common.error_detection import extract_visible_text
    from optics_framework.engines.drivers import selenium_locator
    from optics_framework.engines.elementsources.selenium_find_element import SeleniumFindElement
    from optics_framework.engines.elementsources.selenium_page_source import SeleniumPageSource

    with _driver_on(server_url, "") as driver:
        match = selenium_locator.find(driver, "Accept terms")
        sources = [source(driver=driver).get_page_source()[0] for source in (SeleniumFindElement, SeleniumPageSource)]
        # Reading the page leaves the driver in the frame of the last match, so it can still act on it.
        match.click()
        assert selenium_locator.find(driver, "Terms accepted") is not None
    nested = "//iframe[@id='checkout']/following-sibling::optics-frame[1]//iframe/following-sibling::optics-frame[1]//button"
    for html in sources:
        assert [button.text for button in etree.HTML(html).xpath(nested)] == ["Accept terms"]
        text = extract_visible_text(html)
        assert "Accept terms" in text
        assert not [leak for leak in ("<", "onclick", "getElementById") if leak in text]


@pytest.mark.parametrize("page", ["", "?scale"], ids=["plain_iframe", "scaled_bordered_iframe"])
def test_a_frame_row_has_the_bounds_its_element_has_on_the_page(server_url, page):
    from optics_framework.engines.drivers import selenium_locator
    from optics_framework.engines.elementsources.selenium_page_source import SeleniumPageSource

    with _driver_on(server_url, page) as driver:
        rows = SeleniumPageSource(driver=driver).get_interactive_elements(None)
        row = next(r for r in rows if r["text"] == "Accept terms")
        checkout = next(r for r in rows if r["text"] == "Checkout" and not r.get("loc", "").startswith("frame="))
        (x1, y1), (x2, y2) = selenium_locator.bbox(selenium_locator.find(driver, "Accept terms"))
    got = tuple(row["bounds"][k] for k in ("x1", "y1", "x2", "y2"))
    # The row's bounds come from the page source's script; the located element's from its rect: both on the page.
    assert got == pytest.approx((x1, y1, x2, y2), abs=1)
    outer = checkout["bounds"]
    assert outer["x1"] <= x1 < x2 <= outer["x2"]
    assert outer["y1"] <= y1 < y2 <= outer["y2"]


@pytest.fixture
def cross_origin_frames():
    """frames.html on 127.0.0.1 with its checkout frame on localhost, another site, so Chrome runs it out of process."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=FIXTURE))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    yield f"http://127.0.0.1:{port}/frames.html?checkout=http://localhost:{port}/frame_checkout.html"
    server.shutdown()


async def test_mcp_lists_and_taps_elements_inside_cross_origin_iframes(server_url, cross_origin_frames, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session",
            {"driver": "selenium", "url": server_url, "capabilities": {**CAPABILITIES, "browserURL": cross_origin_frames}},
        )
        session_id = started.content[0].text.split()[1]
        try:
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Accept terms"})
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            rows = {(el["label"], el.get("loc", "").startswith("frame=")): el for el in json.loads(resource[0].text)}
            frame_pay, terms = rows[("Pay now", True)], rows[("Accept terms", True)]

            # The nested iframe's title holds " >> ", so its frame step must keep the quoted selector whole.
            assert terms["loc"].startswith('frame=css=#checkout >> frame=css=iframe[title="Terms >> conditions"] >> ')
            await client.call_tool("press_element", {"session_id": session_id, "element": frame_pay["loc"]})
            await client.call_tool("press_element", {"session_id": session_id, "element": terms["loc"]})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Paid with"})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Terms accepted"})
            source = await client.read_resource(f"optics://session/{session_id}/source")
            assert "Terms accepted" in source[0].text
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})
