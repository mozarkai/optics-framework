"""Web journeys through a chromedriver WebDriver server against the local fixture site."""

import json
import pathlib
import xml.etree.ElementTree as ET  # nosec B405

import pytest

pytest.importorskip("selenium")

from optics_framework.helper.execute import run_project  # noqa: E402

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()
# A renderer that hangs on a local fixture page fails any journey in 30 s, not chromedriver's default 300 s.
CAPABILITIES = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}, "timeouts": {"pageLoad": 30000}}

CONFIG = """\
driver_sources:
  - selenium:
      enabled: true
      url: {url}
      capabilities:
        browserName: chrome
        goog:chromeOptions:
          args: ["--headless=new"]
        timeouts:
          pageLoad: 30000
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


@pytest.mark.parametrize("label, shown", [
    ("Fixed banner", True),
    ("Escaped menu", True),
    ("Clipped menu", False),
    ("Clipped by transform", False),
    ("Clipped by content visibility", False),
    ("Clipped by will change contain", False),
])
def test_visibility_follows_which_ancestors_clip_a_positioned_element(tmp_path, server_url, label, shown):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'pinned.html').as_uri()}",
        f"Assert Presence,{label},2",
        f"Assert Visibility,{label},2",
    ])
    assert run_project(project, use_printer=False) is shown
    if not shown:
        report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
        assert report.find(".//kw[@name='Assert Presence'][@status='PASS']") is not None
        assert report.find(".//kw[@name='Assert Visibility'][@status='FAIL']") is not None


def test_a_journey_reads_what_the_page_copied_and_pastes_what_it_set(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'clipboard.html').as_uri()}",
        "Press Element,Copy code",
        "Assert Presence,Copied",
        "Get Clipboard Text,store_as=copied",
        "Assert Equality,${copied},REF-2026",
        "Set Clipboard Text,WELCOME2026",
        "Press Element,Paste",
        "Assert Presence,Pasted",
        "Assert Text,css=#code,WELCOME2026,2",
    ])

    assert run_project(project, use_printer=False) is True


def test_a_drag_that_fails_after_the_press_lets_go_of_the_button(server_url):
    from selenium.webdriver.common.by import By

    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.common.eventSDK import EventSDK
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    capabilities = {**CAPABILITIES, "browserURL": (FIXTURE / "grab.html").as_uri()}
    driver = SeleniumDriver({"url": server_url, "capabilities": capabilities}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.launch_app()
    try:
        browser = driver.require_webdriver()
        grab, zone = browser.find_element(By.ID, "grab"), browser.find_element(By.ID, "zone")
        with pytest.raises(OpticsError) as failed:
            driver.drag(grab, zone)
        assert (failed.value.code, browser.find_element(By.ID, "buttons").text) == (Code.E0401, "down up")
    finally:
        driver.terminate()


def test_get_logs_reads_chromes_console_and_page_errors(tmp_path, server_url):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"selenium": {"enabled": True, "url": server_url, "capabilities": CAPABILITIES}}],
        "elements_sources": [{"selenium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    try:
        optics.launch_app((FIXTURE / "console.html").as_uri())
        optics.assert_presence("Console ready")
        errors = optics.get_logs(level="error", since_last_call="true")
        again = optics.get_logs(level="error", since_last_call="true")
    finally:
        optics.quit()

    assert ("console", "checkout failed") in {(r["source"], r["message"]) for r in errors}
    assert any(r["source"] == "pageerror" and "late failure" in r["message"] for r in errors)
    assert again == []


def test_a_press_at_a_point_reaches_an_svg_icon(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'icons.html').as_uri()}",
        "Press By Percentage,50,50",
        "Assert Presence,Saved,2",
    ])
    assert run_project(project, use_printer=False) is True


def _popup_project(tmp_path, server_url, rule, steps):
    project = _project(tmp_path, server_url, [f"Launch Other App,{(FIXTURE / 'consent.html').as_uri()}", *steps])
    (tmp_path / "popup_rules.json").write_text(json.dumps([rule]), encoding="utf-8")
    return project


def _report(tmp_path):
    return (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")


@pytest.mark.parametrize("detect", [
    {"text_contains": ["we use cookies"]},
    {"resource_id": "consent-title"},
    {"xpath": "//div[@aria-modal='true']//h2/text()"},
    {"xpath": "boolean(//*[@id='consent-title'])"},
    {"xpath": "//p/text()[contains(., 'on this site')]"},
], ids=["text", "id", "xpath", "scalar-xpath", "text-after-hidden"])
def test_a_popup_over_the_page_is_dismissed_by_its_own_button_before_the_press(tmp_path, server_url, detect):
    rule = {
        "name": "Cookies", "check": "before_every_step", "detect": detect,
        "action": {"type": "tap", "target": "Accept"},
    }
    project = _popup_project(tmp_path, server_url, rule, [
        "Press Element,css=#pay",
        "Assert Presence,Paid,2",
        "Press Element,css=#pay",
    ])

    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("button", ["css=#accept", "css=#close"], ids=["text-button", "icon-button"])
def test_a_failed_lookup_dismisses_the_popup_and_looks_again(tmp_path, server_url, button):
    rule = {
        "name": "Cookies", "detect": {"resource_id": "consent-title"},
        "action": {"type": "tap", "target": button},
    }
    project = _popup_project(tmp_path, server_url, rule, ["Assert Presence,Email receipt,2"])

    assert run_project(project, use_printer=False) is True


def test_a_popup_without_a_rule_is_named_in_the_report(tmp_path, server_url):
    rule = {"name": "Updates", "detect": {"text_contains": ["New version"]}, "action": {"type": "back"}}
    project = _popup_project(tmp_path, server_url, rule, ["Assert Presence,css=#not-on-the-page,2"])

    assert run_project(project, use_printer=False) is False
    assert "A popup with no rule is on screen" in _report(tmp_path)
    assert "Cookie preferences" in _report(tmp_path)


@pytest.mark.parametrize("hidden", [
    {"text_contains": ["Cookie preferences", "Session expired", "Draft saved"]},
    {"resource_id": "consent-title"},
    {"xpath": "//*[@role='dialog' or @role='alertdialog']"},
], ids=["text", "id", "xpath"])
def test_hidden_popups_neither_match_a_rule_nor_count_as_unknown(tmp_path, server_url, hidden):
    project = _popup_project(tmp_path, server_url, {
        "name": "Hidden", "check": "before_every_step", "detect": hidden, "action": {"type": "none"}, "then": "stop_run",
    }, ["Assert Presence,css=#not-on-the-page,2"])
    page = (FIXTURE / "consent.html").read_text(encoding="utf-8").replace('<div id="consent">', '<div id="consent" class="closed">')
    closed = tmp_path / "closed.html"
    closed.write_text(page, encoding="utf-8")
    modules = tmp_path / "modules" / "modules.csv"
    modules.write_text(
        modules.read_text(encoding="utf-8").replace((FIXTURE / "consent.html").as_uri(), closed.as_uri()), encoding="utf-8"
    )

    assert run_project(project, use_printer=False) is False
    assert "A popup with no rule is on screen" not in _report(tmp_path)
    assert "Popup 'Hidden'" not in _report(tmp_path)
    assert "css=#not-on-the-page" in _report(tmp_path)
