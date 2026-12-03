"""Web journeys through ChromeDriver and GeckoDriver against the local fixture site."""

import json
import os
import pathlib
import shutil
import xml.etree.ElementTree as ET  # nosec B405

import pytest

REQUESTED_BROWSERS = os.environ.get("OPTICS_TEST_SELENIUM_BROWSERS")
if not REQUESTED_BROWSERS:
    pytest.importorskip("selenium")

from selenium.webdriver.chrome.service import Service as ChromeService  # noqa: E402
from selenium.webdriver.common.selenium_manager import SeleniumManager  # noqa: E402
from selenium.webdriver.firefox.service import Service as FirefoxService  # noqa: E402

from optics_framework.helper.execute import run_project  # noqa: E402

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()
BROWSERS = [name.strip() for name in (REQUESTED_BROWSERS or "chrome").split(",")]

CONFIG = """\
driver_sources:
  - selenium:
      enabled: true
      url: {url}
      capabilities: {capabilities}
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


@pytest.fixture(scope="module", params=BROWSERS)
def browser(request, tmp_path_factory):
    name = request.param
    if name not in {"chrome", "firefox"}:
        pytest.fail(f"Unknown Selenium journey browser: {name!r}; use chrome or firefox")
    try:
        paths = SeleniumManager().binary_paths(["--browser", name, "--offline", "--avoid-stats"])
        if not all(paths.get(key) and pathlib.Path(paths[key]).is_file() for key in ("driver_path", "browser_path")):
            raise FileNotFoundError(f"Selenium Manager did not find {name} and its driver: {paths}")
    except Exception as e:
        if REQUESTED_BROWSERS:
            pytest.fail(f"Requested Selenium journey browser {name} is unavailable: {e}", pytrace=False)
        pytest.skip(f"{name} and its driver are not installed: {e}")
    marker = f"Optics-{name}-journey"
    if name == "chrome":
        service_type, key = ChromeService, "goog:chromeOptions"
        options = {"args": ["--headless=new", f"--user-agent={marker}"]}
    else:
        service_type, key = FirefoxService, "moz:firefoxOptions"
        options = {"args": ["-headless"], "prefs": {"general.useragent.override": marker}}
    capabilities = {"browserName": name, key: {**options, "binary": str(pathlib.Path(paths["browser_path"]).resolve())}}
    service = service_type(
        executable_path=str(pathlib.Path(paths["driver_path"]).resolve()),
        log_output=str(tmp_path_factory.getbasetemp() / f"selenium-{name}.log"),
    )
    try:
        service.start()
        yield {"name": name, "url": service.service_url, "capabilities": capabilities, "marker": marker}
    finally:
        service.stop()


def _project(tmp_path, browser, steps, config=CONFIG):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{STORE_URL}",
        *(f"Journey,{step}" for step in steps),
        "Close Store,Close And Terminate App",
    ]
    files = {
        "config.yaml": config.format(url=browser["url"], capabilities=json.dumps(browser["capabilities"])),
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


def test_suite_replays_a_sign_in_journey(tmp_path, browser):
    marker = browser["marker"]
    project = _project(tmp_path, browser, [
        f"Assert Presence,css=html[data-user-agent='{marker}'],3",
        "Enter Text,${password_field},secret",
        "Press Element,Sign in",
        "Assert Presence,Welcome",
        "Press Element,${orders_link}",
        "Assert Visibility,Your orders",
        "Go Back",
        "Assert Presence,Optics Store",
    ])
    assert run_project(project, use_printer=False) is True


def test_a_press_waits_for_content_rendered_after_a_click(tmp_path, browser):
    project = _project(tmp_path, browser, [*SIGN_IN_TO_ORDERS, "Assert Presence,Gift wrap"])
    assert run_project(project, use_printer=False) is True


def test_visibility_fails_for_an_element_its_parent_clips(tmp_path, browser):
    project = _project(tmp_path, browser, [*SIGN_IN_TO_ORDERS, "Assert Presence,Gift wrap", "Assert Visibility,Gift wrap,2"])
    assert run_project(project, use_printer=False) is False
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
    assert report.find(".//testcase[@kind='suite_setup']").get("status") == "PASS"
    failure = report.find(".//kw[@name='Assert Visibility'][@status='FAIL']")
    assert failure is not None
    assert failure.get("code") == "E0201"


def test_a_missing_element_fails_the_run(tmp_path, browser):
    project = _project(tmp_path, browser, ["Assert Presence,css=#not-on-the-page,2"])
    assert run_project(project, use_printer=False) is False
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")  # nosec B314
    assert report.find(".//testcase[@kind='suite_setup']").get("status") == "PASS"
    failure = report.find(".//kw[@name='Assert Presence'][@status='FAIL']")
    assert failure is not None
    assert failure.get("code") == "E0201"


def test_a_failed_step_leaves_the_screen_elements(tmp_path, browser):
    project = _project(tmp_path, browser, ["Press Element,#not-on-the-page"])

    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [f["step"] for f in failures] == ["Press Element (#not-on-the-page)"]
    assert any(e.get("label") == "Sign in" for e in failures[0]["elements"])


def test_native_dropdown_fails_without_clicking_an_unrelated_button(tmp_path, browser):
    project = _project(tmp_path, browser, [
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


async def test_mcp_session_offers_unique_locators_for_the_suite(browser, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session",
            {"driver": "selenium", "url": browser["url"], "capabilities": {**browser["capabilities"], "browserURL": STORE_URL}},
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


def test_a_journey_moves_between_windows(tmp_path, browser):
    project = _project(tmp_path, browser, [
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


def test_a_journey_uploads_a_file_through_its_field_label(tmp_path, browser):
    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")
    project = _project(tmp_path, browser, [
        f"Launch Other App,{(FIXTURE / 'tools.html').as_uri()}",
        "Upload File,Attachment,notes.txt",
        "Assert Presence,Attached: notes.txt",
    ])
    assert run_project(project, use_printer=False) is True


CORNERS_URL = (FIXTURE / "corners.html").as_uri()
IMAGE_CONFIG = CONFIG + "image_detection:\n  - templatematch:\n      enabled: true\n"
BOTTOM_RIGHT = "aoi_x=50,aoi_y=50,aoi_width=50,aoi_height=50"


def _icon_project(tmp_path, browser, steps):
    for icon in ("cart_icon.png", "gift_icon.png"):
        shutil.copyfile(FIXTURE / icon, tmp_path / icon)
    return _project(tmp_path, browser, [f"Launch Other App,{CORNERS_URL}", *steps], config=IMAGE_CONFIG)


def test_a_journey_presses_an_icon_by_its_image_and_inside_an_area(tmp_path, browser):
    project = _icon_project(tmp_path, browser, [
        "Press Element,cart_icon.png",
        "Assert Presence,1 top icon",
        "Press Element,cart_icon.png,index=1",
        "Assert Presence,2 bottom icon",
        f"Press Element,cart_icon.png,{BOTTOM_RIGHT}",
        "Assert Presence,3 bottom icon",
        f"Press Element,Add to cart,index=1,{BOTTOM_RIGHT}",
        "Assert Presence,4 bottom button",
    ])
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("step", [
    pytest.param(f"Press Element,Add to cart,{BOTTOM_RIGHT}", id="a match outside the area"),
    pytest.param("Assert Presence,gift_icon.png,2", id="an image the page does not show"),
])
def test_a_step_fails_on_what_its_area_or_the_page_does_not_hold(tmp_path, browser, step):
    assert run_project(_icon_project(tmp_path, browser, [step]), use_printer=False) is False


def test_native_dropdown_fails_without_clicking_an_unrelated_button(tmp_path, browser):
    project = _project(tmp_path, browser, [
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


async def test_mcp_session_offers_unique_locators_for_the_suite(browser, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session",
            {"driver": "selenium", "url": browser, "capabilities": {**CAPABILITIES, "browserURL": STORE_URL}},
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


def test_a_journey_moves_between_windows(tmp_path, browser):
    project = _project(tmp_path, browser, [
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


def test_a_journey_uploads_a_file_through_its_field_label(tmp_path, browser):
    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")
    project = _project(tmp_path, browser, [
        f"Launch Other App,{(FIXTURE / 'tools.html').as_uri()}",
        "Upload File,Attachment,notes.txt",
        "Assert Presence,Attached: notes.txt",
    ])
    assert run_project(project, use_printer=False) is True
