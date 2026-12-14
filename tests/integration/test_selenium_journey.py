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
CAPABILITIES = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new", "--use-mock-keychain"]}, "timeouts": {"pageLoad": 30000}}

CONFIG = """\
driver_sources:
  - selenium:
      enabled: true
      url: {url}
      capabilities:
        browserName: chrome
        goog:chromeOptions:
          args: ["--headless=new", "--use-mock-keychain"]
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


def test_a_stale_first_locator_costs_one_look_not_a_timeout(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        "Enter Text,${password_field},secret", "Press Element,${sign_in}", "Assert Presence,Welcome",
    ])
    (tmp_path / "test_data" / "elements.csv").write_text(
        "Element_Name,Element_ID,Element_ID_2\npassword_field,css=#password,\nsign_in,css=#stale-sign-in-id,Sign in\n",
        encoding="utf-8",
    )

    assert run_project(project, use_printer=False) is True
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
    press = next(kw for kw in report.iter("kw") if kw.get("name") == "Press Element")
    # The default element_timeout_ms is 10000; "Sign in" is on the page from the start.
    assert float(press.get("elapsed")) < 5.0


def test_a_later_locator_whose_click_was_intercepted_gets_its_own_try(tmp_path, server_url):
    # A cover takes the first click on #submit, so the ladder tries again with whole waits and presses it once the
    # cover is gone.
    page = tmp_path / "covered.html"
    page.write_text(
        "<button id='submit' onclick=\"document.body.append('Paid')\">Submit</button>"
        "<div id='cover' style='position:fixed;inset:0'></div>"
        "<script>setTimeout(() => document.getElementById('cover').remove(), 3000);</script>",
        encoding="utf-8",
    )
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{page.as_uri()}", "Press Element,${submit}", "Assert Presence,Paid",
    ])
    (tmp_path / "test_data" / "elements.csv").write_text(
        "Element_Name,Element_ID,Element_ID_2\nsubmit,css=#gone,css=#submit\n", encoding="utf-8",
    )

    assert run_project(project, use_printer=False) is True


def test_text_after_an_icon_or_an_inline_element_is_found(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'locators.html').as_uri()}",
        "Assert Presence,items in cart,2",
        "Press Element,Save draft",
        "Assert Presence,hit draft",
    ])
    assert run_project(project, use_printer=False) is True


def test_actions_skip_a_hidden_match_of_their_element(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'cart.html').as_uri()}",
        "Press Element,Remove,index=1",
        "Assert Presence,Removed Cake,2",
        "Get Text,css=.total,store_as=total",
        "Assert Equality,${total},$25.00",
        "Press Element,Checkout",
        "Assert Presence,Checking out,2",
    ])
    assert run_project(project, use_printer=False) is True


def test_a_hidden_element_is_present_but_not_found_to_act_on(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'cart.html').as_uri()}",
        "Assert Presence,Saved carts,2",
        "Press Element,Saved carts",
    ])

    assert run_project(project, use_printer=False) is False
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
    assert report.find(".//kw[@name='Assert Presence'][@status='PASS']") is not None
    assert report.find(".//kw[@name='Press Element'][@status='FAIL']").get("code") == "E0201"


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


def test_a_journey_uploads_a_file_through_its_label_or_a_hidden_field(tmp_path, server_url):
    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'tools.html').as_uri()}",
        "Upload File,css=#avatar,notes.txt",
        "Assert Presence,Avatar: notes.txt",
        "Upload File,Attachment,notes.txt",
        "Assert Presence,Attached: notes.txt",
    ])
    assert run_project(project, use_printer=False) is True


def test_visibility_follows_which_ancestors_clip_a_positioned_element(tmp_path, server_url):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{(FIXTURE / 'pinned.html').as_uri()}",
        "Assert Presence,Clipped menu,2",
        "Assert Visibility,Clipped menu,2",
    ])
    assert run_project(project, use_printer=False) is False
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
    assert report.find(".//kw[@name='Assert Presence'][@status='PASS']") is not None
    assert report.find(".//kw[@name='Assert Visibility'][@status='FAIL']") is not None


# What Assert Visibility shows on pinned.html; the element lists mark the rest off-screen.
PINNED_SHOWN = {
    "Fixed banner": True,
    "Escaped menu": True,
    "Clipped menu": False,
    "Clipped by transform": False,
    "Clipped by content visibility": False,
    "Clipped by will change contain": False,
    "Tall under a sideways clip": True,
    "Inside a boxless parent": True,
    "Faded banner": False,
    "Faded button": False,
    "Popover over a transform": True,
}


def test_listed_elements_are_off_screen_only_where_an_ancestor_that_contains_them_clips(tmp_path, server_url):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"selenium": {"enabled": True, "url": server_url, "capabilities": CAPABILITIES}}],
        "elements_sources": [{"selenium_page_source": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
    })
    try:
        optics.launch_app((FIXTURE / "pinned.html").as_uri())
        rows = {row["text"]: row for row in optics.get_interactive_elements()}
    finally:
        optics.quit()
    assert {label: not rows[label].get("offscreen") for label in PINNED_SHOWN} == PINNED_SHOWN


@pytest.mark.parametrize("device", ["phone", "tv"])
def test_appium_web_pages_show_only_what_no_ancestor_that_contains_it_clips(server_url, device):
    """Chrome stands in for a phone's browser, which ``AppiumWeb`` reads, and for a TV's web app, which
    ``AppiumFindElement`` reads as webOS 4 runs it."""
    pytest.importorskip("appium")
    from selenium import webdriver

    from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
    from optics_framework.engines.elementsources.appium_web import AppiumWeb
    from tests.units.fake_appium import ChromeOnAPhone, ChromeOnATv

    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    browser = webdriver.Remote(server_url, options=options)
    source = AppiumWeb(ChromeOnAPhone(browser)) if device == "phone" else AppiumFindElement(ChromeOnATv(browser))
    try:
        browser.get((FIXTURE / "pinned.html").as_uri())
        shown = source.check_elements([f"//div[text()='{label}']" for label in PINNED_SHOWN], visible=True)
    finally:
        browser.quit()
    assert dict(zip(PINNED_SHOWN, shown)) == PINNED_SHOWN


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


OFFLINE_AND_BACK = [
    "Assert Text,css=#state,Online",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 1: synced",
    "Set Network,offline",
    "Assert Text,css=#state,You're offline",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 2: failed",
    "Set Network,online",
    "Assert Text,css=#state,Online",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 3: synced",
]


def test_a_journey_goes_offline_fails_to_sync_and_syncs_once_back_online(tmp_path, server_url, fixture_site):
    project = _project(tmp_path, server_url, [f"Launch Other App,{fixture_site}/network_state.html", *OFFLINE_AND_BACK])

    assert run_project(project, use_printer=False) is True


def test_online_brings_back_a_tab_that_went_offline_before_the_session_switched_away(tmp_path, server_url, fixture_site):
    project = _project(tmp_path, server_url, [
        f"Launch Other App,{fixture_site}/network_state.html",
        "Press Element,Open in a new tab",
        "Set Network,offline",
        "Assert Text,css=#state,You're offline",
        "Switch Window,Order in a second tab",
        "Assert Text,css=#state,You're offline",
        "Set Network,online",
        "Assert Text,css=#state,Online",
        "Switch Window,Order",
        "Assert Text,css=#state,Online",
        "Press Element,Sync order",
        "Assert Text,css=#result,Sync 1: synced",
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
