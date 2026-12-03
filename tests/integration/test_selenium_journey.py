"""Web journeys through a chromedriver WebDriver server against the local fixture site."""

import json
import pathlib
import socket
import subprocess
import time
import xml.etree.ElementTree as ET  # nosec B405
from types import SimpleNamespace

import pytest

pytest.importorskip("selenium")

from selenium import webdriver  # noqa: E402
from selenium.webdriver.chrome.options import Options as ChromeOptions  # noqa: E402
from selenium.webdriver.common.by import By  # noqa: E402
from selenium.webdriver.common.selenium_manager import SeleniumManager  # noqa: E402
from selenium.webdriver.support.ui import Select  # noqa: E402

from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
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
        "Select Dropdown Option,css=#size,Extra large",
        "Assert Text,css=#size,XL,2",
        "Select Dropdown Option,css=#size,Compact",
        "Assert Text,css=#size,S,2",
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


def test_native_dropdown_rejects_disabled_labelled_option_without_success_event(server_url):
    options = ChromeOptions()
    options.add_argument("--headless=new")
    browser = webdriver.Remote(command_executor=server_url, options=options)
    captured_events = []

    def capture_event(event_name, timestamp):
        captured_events.append((event_name, timestamp))

    event_sdk = SimpleNamespace(
        get_current_time_for_events=lambda: "timestamp",
        capture_event_with_time_input=capture_event,
    )
    selenium_driver = SeleniumDriver(
        {"url": server_url, "capabilities": CAPABILITIES},
        event_sdk=event_sdk,
    )
    selenium_driver.driver = browser

    try:
        browser.get((FIXTURE / "state.html").as_uri())
        dropdown = browser.find_element(By.ID, "size")
        unavailable = browser.find_element(By.CSS_SELECTOR, '#size option[label="Unavailable"]')

        assert not unavailable.is_enabled()
        with pytest.raises(NotImplementedError, match="You may not select a disabled option"):
            selenium_driver.select_option(dropdown, "Unavailable", event_name="disabled-selection")

        assert Select(dropdown).first_selected_option.text == "Small"
        assert not unavailable.is_selected()
        assert captured_events == []
    finally:
        browser.quit()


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
