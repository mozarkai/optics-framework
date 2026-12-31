"""Web journeys through a chromedriver WebDriver server against the local fixture site."""

import csv
import io
import json
import pathlib
import xml.etree.ElementTree as ET  # nosec B405

import pytest

pytest.importorskip("selenium")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.integration import network_checks  # noqa: E402
from tests.integration.network_shop import COOKIE, SECRET_KEY, SECRET_NUMBER, SECRET_VALUE, TICKET  # noqa: E402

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
search_field,css=label input
"""


def _project(tmp_path, server_url, steps, config=CONFIG, launch_url=STORE_URL):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{launch_url}",
        *(f"Journey,{step}" for step in steps),
        "Close Store,Close And Terminate App",
    ]
    files = {
        "config.yaml": config.format(url=server_url),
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
        "Assert Text,css=#tabs,Second tab open",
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


@pytest.mark.parametrize(("during_the_hold", "shown"), [
    pytest.param("setTimeout(() => { const end = performance.now() + 900; while (performance.now() < end); }, 300)",
                 "Editing then released", id="the page freezes until after the release is due"),
    pytest.param("setTimeout(() => location.reload(), 700)", "Waiting", id="the page reloads"),
])
def test_a_long_press_counts_and_ends_whatever_the_page_does_during_it(tmp_path, server_url, during_the_hold, shown):
    page = tmp_path / "hold.html"
    page.write_text(f"""<!doctype html><button>Hold to edit</button><p id="shown">Waiting</p><script>
        const shown = document.getElementById("shown");
        let timer;
        document.addEventListener("pointerdown", () => {{
          timer = setTimeout(() => {{ shown.textContent = "Editing"; }}, 600);
          {during_the_hold};
        }});
        document.addEventListener("pointerup", () => {{ clearTimeout(timer); shown.textContent += " then released"; }});
    </script>""", encoding="utf-8")
    project = _project(tmp_path, server_url, ["Long Press Element,Hold to edit", f"Assert Presence,{shown},3"],
                       launch_url=page.as_uri())
    assert run_project(project, use_printer=False) is True


def _driver_on(page, server_url, capabilities):
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    driver = SeleniumDriver({"url": server_url, "capabilities": {**CAPABILITIES, **capabilities}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    driver.launch_app(page.as_uri())
    return driver


def test_a_long_press_that_opens_an_alert_the_session_keeps_open_passes(tmp_path, server_url):
    page = tmp_path / "alert.html"
    # The page is busy when the hold ends, so the alert opens while the driver waits for the page's due timers.
    page.write_text("""<button id="first">First</button><button id="second">Second</button><script>
        document.getElementById("first").addEventListener("pointerdown", () => {
          setTimeout(() => { const end = performance.now() + 600; while (performance.now() < end); }, 50);
          setTimeout(() => alert("Edit?"), 100);
        });
        document.getElementById("second").addEventListener("pointerdown", () => { window.pressed = true; });
    </script>""", encoding="utf-8")
    driver = _driver_on(page, server_url, {"unhandledPromptBehavior": "ignore"})
    browser = driver.require_webdriver()
    try:
        driver.long_press(browser.find_element("id", "first"), 0.2)
        browser.switch_to.alert.accept()
        assert browser.execute("getTimeouts")["value"]["script"] == 30000
        driver.long_press(browser.find_element("id", "second"), 0.2)
        assert browser.execute_script("return window.pressed") is True
    finally:
        driver.terminate()


def test_a_long_press_ends_on_a_stopped_page_when_the_session_never_times_a_script_out(tmp_path, server_url):
    page = tmp_path / "stopped.html"
    page.write_text("<button onpointerdown='window.setTimeout = () => 0' onpointerup='window.released = true'>Hold</button>",
                    encoding="utf-8")
    driver = _driver_on(page, server_url, {"timeouts": {"script": None}, "element_timeout_ms": 1000})
    browser = driver.require_webdriver()
    try:
        driver.long_press(browser.find_element("css selector", "button"), 0.2)
        assert browser.execute_script("return window.released") is True
        assert browser.execute("getTimeouts")["value"]["script"] is None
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


# Wait For Response reads each browser's responses over WebDriver BiDi. These are the Playwright journey's
# network rows; a script that awaits returns its promise, which Execute Script waits for. Selenium finds the
# Search label's text, not its field, so the rows name the field.
SEARCH_FIELD = "css=label input"

def _sources(capabilities):
    return {
        "driver_sources": [{"selenium": {"enabled": True, "url": "{url}", "capabilities": capabilities}}],
        # The rows find elements only; a screenshot and page source at every step would only slow them.
        "elements_sources": [{"selenium_find_element": {"enabled": True}}],
    }


def _network_project(tmp_path, browser_server, shop, steps):
    url, capabilities = browser_server
    # JSON is YAML, and the doubled braces survive _project's format().
    config = json.dumps(_sources({**capabilities, "capture_responses": True})).replace("{", "{{").replace("}", "}}").replace("{{url}}", "{url}")
    return _project(tmp_path, url, steps, config=config, launch_url=f"{shop}/network.html")


def _step(keyword, *params):
    row = io.StringIO()
    csv.writer(row).writerow([keyword, *params])
    return row.getvalue().rstrip("\r\n")


def _report(project):
    suite = ET.parse(pathlib.Path(project, "execution_output", "junit_output.xml")).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return suite


def _failure(project):
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    return failure.get("message", "")


def test_without_capture_responses_a_session_opens_no_bidi_and_its_wait_names_the_capability(server_url, shop):
    from selenium.webdriver.common.by import By

    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    driver = SeleniumDriver({"url": server_url, "capabilities": CAPABILITIES}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.launch_app(f"{shop}/network.html")
    try:
        browser = driver.require_webdriver()
        driver.press_element(browser.find_element(By.XPATH, "//button[.='Load orders']"))
        with pytest.raises(OpticsError) as refused:
            driver.wait_for_response("/api/orders", None, None, 1)
        bidi, offered = browser.capabilities.get("webSocketUrl"), driver.supports("wait_for_response")
    finally:
        driver.terminate()

    assert (bidi, offered, refused.value.code) == (None, False, Code.E0105)
    assert "capture_responses: true" in str(refused.value)


def test_a_journey_waits_for_the_response_that_a_press_causes(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        "Press Element,Load orders",
        # The page fetched /api/orders itself on arrival (n=1); only the press's request (n=2) counts.
        "Wait For Response,**/api/orders*,GET,200,path=$.n,condition=$ == 2,store_as=order",
        """Evaluate,${kept},'"n": 2' in '${order}'""",
        "Assert Equality,${kept},True",
        "Press Element,Load legacy",
        "Wait For Response,/api/legacy,path=$.name,condition=$ == 'café'",
        "Press Element,Load slow",
        "Assert Presence,Loaded slow",
        "Wait For Response,/api/slow,timeout=5",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=500,timeout=5",
    ])

    assert run_project(project, use_printer=False) is True


def test_wait_filters_the_status_and_method_and_reports_the_response_seen(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "return fetch('/api/fail').then(response => response.text())"),
        "Wait For Response,/api/fail,POST,status=200,timeout=3",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No POST 200 response to '/api/fail' came within 3s" in failure
    assert f"GET 500 {shop}/api/fail" in failure


def test_a_secret_in_a_response_never_reaches_the_report(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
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


def test_consecutive_waits_claim_each_response_in_completion_order(tmp_path, browser_server, shop):
    fetch_pair = """
        window.heldOrder = fetch('/api/ordered/held').then(response => response.text());
        return fetch('/api/ordered/fast').then(response => response.text()).then(() => fetch('/api/release'));
    """
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", fetch_pair),
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fast'",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'held'",
        "Wait For Response,/api/ordered/,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/ordered/' came within 1s" in _failure(project)


def test_enter_text_invalidates_a_request_still_in_flight(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "window.heldOrder = fetch('/api/ordered/held').then(response => response.text()); return true;"),
        "Enter Text,${search_field},tea",
        "Assert Presence,Loaded fresh",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fresh'",
    ])
    assert run_project(project, use_printer=False) is True


def test_background_responses_cannot_satisfy_an_active_page_wait(tmp_path, browser_server, shop):
    open_tab = "window.other = window.open('/network.html?background'); return true;"
    fetch_in_both_tabs = """
        await other.fetch('/api/tab?background').then(response => response.text());
        await fetch('/api/tab?active').then(response => response.text());
    """
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "document.title = 'Active orders';"),
        _step("Execute Script", open_tab),
        "Assert Presence,Orders feed",
        "Switch Window,Active orders",
        _step("Execute Script", f"return (async () => {{ {fetch_in_both_tabs} }})();"),
        "Wait For Response,/api/tab,path=$.tab,condition=$ == 'active'",
        "Wait For Response,/api/tab,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/tab' came within 1s" in _failure(project)


def test_url_globs_include_the_query_and_respect_path_boundaries(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "return fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/*/orders?mode=full,timeout=3",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"GET 200 {shop}/api/deep/orders" in _failure(project)

    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders?mode=*,path=$.query,condition=$ == 'mode=full'",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"No response to '{shop}/**/orders' came within 1s" in _failure(project)


def test_oversized_responses_keep_only_metadata_whether_compressed_or_not(tmp_path, browser_server, shop):
    script = """
        return (async () => {
            for (const url of ['/api/large', '/api/compressed']) {
                await fetch(url).then(response => response.arrayBuffer());
            }
        })();
    """
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", script),
        "Wait For Response,/api/large,status=200,store_as=large",
        """Evaluate,${large_skipped},'"reason": "too large"' in '${large}'""",
        "Assert Equality,${large_skipped},True",
        "Wait For Response,/api/compressed,status=200,store_as=compressed",
        """Evaluate,${compressed_skipped},'"reason": "too large"' in '${compressed}'""",
        "Assert Equality,${compressed_skipped},True",
    ])
    assert run_project(project, use_printer=False) is True


def test_an_open_stream_times_out_while_page_requests_still_complete(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Execute Script", "return (async () => { await fetch('/api/stream'); await fetch('/api/orders'); })();"),
        "Wait For Response,/api/orders,path=$.n,condition=$ == 2,timeout=3",
        "Wait For Response,/api/stream,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No response to '/api/stream' came within 1s" in failure
    assert "streaming response" in failure


def test_a_failed_response_condition_redacts_nested_keys_strings_and_numbers(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        _step("Enter Text", "${search_field}", "@:" + SECRET_KEY),
        _step("Enter Text", "${search_field}", "@:" + SECRET_VALUE),
        _step("Enter Text", "${search_field}", "@:" + str(SECRET_NUMBER)),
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


def _sdk(tmp_path, url, capabilities):
    sdk = Optics()
    # An SDK session has no project whose steps could turn capture on.
    config = _sources({**capabilities, "capture_responses": True})
    config["driver_sources"][0]["selenium"]["url"] = url
    sdk.setup(config=config, execution_output_path_param=str(tmp_path))
    return sdk


@pytest.fixture(scope="module")
def _browser_sdk(tmp_path_factory, browser_server):
    """One session per browser for the SDK rows: each row opens its own shop page, which moves the cut-off."""
    sdk = _sdk(tmp_path_factory.mktemp("sdk"), *browser_server)
    try:
        sdk.launch_app("about:blank")
        yield sdk
    finally:
        sdk.quit()


@pytest.fixture
def orders_sdk(_browser_sdk, shop):
    # Launch App on a running session reloads its first URL, so each row opens its page as another app.
    _browser_sdk.launch_other_app(f"{shop}/network.html")
    return _browser_sdk


def test_sdk_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk):
    network_checks.check_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk)


def test_sdk_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk):
    network_checks.check_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk, SEARCH_FIELD)


def test_sdk_failed_conversion_keeps_the_matched_value_private(orders_sdk):
    network_checks.check_failed_conversion_keeps_the_matched_value_private(orders_sdk, SEARCH_FIELD)


@network_checks.invalid_waits
def test_invalid_wait_leaves_matching_response_available(orders_sdk, url, path, condition, code):
    network_checks.check_invalid_wait_leaves_matching_response_available(orders_sdk, url, path, condition, code)


def test_binary_media_type_ignores_filename_parameter(orders_sdk):
    network_checks.check_binary_media_type_ignores_filename_parameter(orders_sdk)


@network_checks.decoded_sizes
def test_decoded_size_controls_response_capture(orders_sdk, route, expected):
    network_checks.check_decoded_size_controls_response_capture(orders_sdk, route, expected)


def test_sdk_wait_before_launch_reports_missing_page(tmp_path):
    sdk = _sdk(tmp_path, "http://127.0.0.1:9/wd/hub", CAPABILITIES)
    try:
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders")
        assert caught.value.code == Code.E0102
    finally:
        sdk.quit()


def test_a_selenium_older_than_4_50_refuses_wait_for_response(tmp_path, server_url, shop, monkeypatch):
    import selenium

    monkeypatch.setattr(selenium, "__version__", "4.49.0")
    sdk = _sdk(tmp_path, server_url, CAPABILITIES)
    try:
        sdk.launch_app(f"{shop}/network.html")
        sdk.press_element("Load orders")
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders", timeout="1")
    finally:
        sdk.quit()
    assert caught.value.code == Code.E0105
    assert "selenium 4.50 or later" in str(caught.value)
    assert "4.49.0 is installed" in str(caught.value)
