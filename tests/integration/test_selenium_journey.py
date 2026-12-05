"""Web journeys through a chromedriver WebDriver server against the local fixture site."""

import csv
import io
import json
import pathlib
import traceback
import xml.etree.ElementTree as ET  # nosec B405

import pytest

pytest.importorskip("selenium")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.integration.network_shop import COOKIE, SECRET_KEY, SECRET_NUMBER, SECRET_VALUE, TICKET  # noqa: E402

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


# Wait For Response reads each browser's responses over WebDriver BiDi. These are the Playwright journey's
# network rows; a script that awaits returns its promise, which Execute Script waits for. Selenium finds the
# Search label's text, not its field, so the rows name the field.
SEARCH_FIELD = "css=label input"

def _sources(capabilities):
    return {
        "driver_sources": [{"selenium": {"enabled": True, "url": "{url}", "capabilities": capabilities}}],
        "elements_sources": [
            {"selenium_find_element": {"enabled": True}},
            {"selenium_page_source": {"enabled": True}},
            {"selenium_screenshot": {"enabled": True}},
        ],
    }


def _network_project(tmp_path, browser_server, shop, steps):
    url, capabilities = browser_server
    # JSON is YAML, and the doubled braces survive _project's format().
    config = json.dumps(_sources(capabilities)).replace("{", "{{").replace("}", "}}").replace("{{url}}", "{url}")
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


def test_a_journey_waits_for_the_response_that_a_press_causes(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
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


def test_wait_filters_the_status_and_method_and_reports_the_response_seen(tmp_path, browser_server, shop):
    project = _network_project(tmp_path, browser_server, shop, [
        "Press Element,Load broken",
        "Wait For Response,/api/fail,POST,status=200,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No POST 200 response to '/api/fail' came within 1s" in failure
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
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/*/orders?mode=full,timeout=1",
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
    config = _sources(capabilities)
    config["driver_sources"][0]["selenium"]["url"] = url
    sdk.setup(config=config, execution_output_path_param=str(tmp_path))
    return sdk


@pytest.fixture
def orders_sdk(tmp_path, browser_server, shop):
    sdk = _sdk(tmp_path, *browser_server)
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
    orders_sdk.enter_text(SEARCH_FIELD, "@:" + secret)
    orders_sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        orders_sdk.wait_for_response("/api/fail", path=f"`{secret}`")
    _assert_private_error(caught.value, Code.E0403, secret)


def test_sdk_failed_conversion_keeps_the_matched_value_private(orders_sdk):
    secret = "boom"
    orders_sdk.enter_text(SEARCH_FIELD, "@:" + secret)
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
    orders_sdk.execute_script(f"return fetch('{route}').then(r => r.arrayBuffer()).then(() => true)")
    response = orders_sdk.wait_for_response(route)
    assert response["status"] == 200
    assert response.get("reason", response["body"]) == expected


def test_sdk_wait_before_launch_reports_missing_page(tmp_path):
    sdk = _sdk(tmp_path, "http://127.0.0.1:9/wd/hub", CAPABILITIES)
    try:
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders")
        assert caught.value.code == Code.E0102
    finally:
        sdk.quit()


def test_a_selenium_older_than_4_44_refuses_wait_for_response(tmp_path, server_url, shop, monkeypatch):
    import selenium

    monkeypatch.setattr(selenium, "__version__", "4.43.0")
    sdk = _sdk(tmp_path, server_url, CAPABILITIES)
    try:
        sdk.launch_app(f"{shop}/network.html")
        sdk.press_element("Load orders")
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders", timeout="1")
    finally:
        sdk.quit()
    assert caught.value.code == Code.E0105
    assert "selenium 4.44 or later" in str(caught.value)
    assert "4.43.0 is installed" in str(caught.value)
