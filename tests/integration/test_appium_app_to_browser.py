import functools
import http.server
import json
import os
import pathlib
import secrets
import shutil
import subprocess  # nosec
import threading
import urllib.request

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

APPIUM_URL = os.environ.get("OPTICS_E2E_APPIUM_URL", "http://127.0.0.1:4723")
FIXTURE = pathlib.Path(__file__).parent / "mobile_web_fixture"
MESSAGES = "com.google.android.apps.messaging"
CHROME = "com.android.chrome"

CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: "{url}"
      capabilities:
        platformName: Android
        automationName: UiAutomator2
        udid: {udid}
        deviceName: {udid}
{browser}elements_sources:
  - appium_find_element:
      enabled: true
  - appium_page_source:
      enabled: true
  - appium_web:
      enabled: true
  - appium_screenshot:
      enabled: true
"""

# With this switch Chrome keeps the page out of Android's accessibility tree, as it does on some phones.
UNLISTED_PAGE = """\
        browserName: Chrome
        goog:chromeOptions:
          args: ["--disable-platform-accessibility-integration"]
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Messages
Order Link,Journey
"""


def _adb(serial, *args):
    return subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, check=True).stdout  # nosec


@pytest.fixture(scope="module")
def emulator():
    serial = os.environ.get("OPTICS_E2E_EMULATOR")
    if not serial:
        pytest.skip("Set OPTICS_E2E_EMULATOR to a disposable emulator; the test clears Messages and Chrome data")
    if not serial.startswith("emulator-"):
        pytest.skip(f"{serial} is not an emulator; the test sends its SMS through the emulator console")
    try:
        urllib.request.urlopen(f"{APPIUM_URL}/status", timeout=3)  # nosec
    except OSError as e:
        pytest.skip(f"No Appium server at {APPIUM_URL}: {e}")
    if shutil.which("adb") is None:
        pytest.skip("adb is not on PATH")
    devices = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout  # nosec
    serials = [line.split()[0] for line in devices.splitlines()[1:] if line.endswith("\tdevice")]
    if serial not in serials:
        pytest.skip(f"{serial} is not booted")
    return serial


@pytest.fixture(scope="module")
def site(emulator):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIXTURE))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    port = server.server_address[1]
    _adb(emulator, "reverse", f"tcp:{port}", f"tcp:{port}")
    yield f"http://localhost:{port}"
    _adb(emulator, "reverse", "--remove", f"tcp:{port}")
    server.shutdown()


@pytest.fixture
def order_link(emulator, site):
    for package in (MESSAGES, CHROME):
        _adb(emulator, "shell", "pm", "clear", package)
    # Chrome asks for notifications at a varying delay after a wipe, sometimes over the page.
    _adb(emulator, "shell", "pm", "grant", CHROME, "android.permission.POST_NOTIFICATIONS")
    # Each test opens its own conversation; Android keeps SMS history across app-data clears.
    sender = f"555{secrets.randbelow(10**7):07d}"
    link = f"{site}/?order={sender}"
    _adb(emulator, "emu", "sms", "send", sender, link)
    return link


def _project(tmp_path, emulator, link, steps):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Messages,Launch App,{MESSAGES}",
        # Messages and Chrome take up to half a minute to show first-run screens after a wipe.
        "Open Messages,Detect And Press,Use Messages without an account,40",
        f"Journey,Assert Presence,{link},40",
        f"Journey,Press Element,{link}",
        f"Journey,Assert Presence,//*[@text='{link}' and @resource-id='message_text'],40",
        # Messages lays out a link preview after the message first appears.
        "Journey,Sleep,5",
        f"Journey,Press Element,//*[@text='{link}' and @resource-id='message_text']",
        "Journey,Detect And Press,//*[@resource-id='com.android.chrome:id/signin_fre_dismiss_button' or @text='Stay signed out'],40",
        *(f"Journey,{step}" for step in steps),
    ]
    return _write(tmp_path, CONFIG.format(url=APPIUM_URL, udid=emulator, browser=""), TEST_CASES, modules)


def _write(tmp_path, config, test_cases, modules):
    files = {
        "config.yaml": config,
        "test_cases/test_cases.csv": test_cases,
        "modules/modules.csv": "\n".join(modules) + "\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


def test_app_script_continues_into_chrome_and_back(tmp_path, emulator, order_link):
    project = _project(tmp_path, emulator, order_link, [
        "Assert Presence,//h1[normalize-space()='Optics Shop']|css=#email,20,all",
        "Enter Text,css=#email,ava@example.com",
        "Press Element,//button[@type='submit']",
        "Assert Visibility,css=#welcome,10",
        "Assert Presence,\"Welcome, ava@example.com\",10",
        "Go Back",
        f"Assert Presence,{order_link},20",
    ])

    assert run_project(project, use_printer=False) is True


def test_pressing_a_hidden_web_element_fails(tmp_path, emulator, order_link):
    project = _project(tmp_path, emulator, order_link, [
        "Assert Presence,css=#promo,20",
        "Press Element,css=#promo",
    ])

    assert run_project(project, use_printer=False) is False
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    assert "'css=#promo' is in the page but not displayed" in report


def test_screen_elements_list_the_whole_page_with_locators(tmp_path, emulator, order_link):
    project = _project(tmp_path, emulator, order_link, [
        "Assert Presence,css=#email,20",
        "Get Interactive Elements,compact=true",
    ])

    assert run_project(project, use_printer=False) is True
    elements = json.loads((tmp_path / "execution_output" / "interactable_elements.json").read_text(encoding="utf-8"))
    by_loc = {element.get("loc"): element for element in elements}
    assert "offscreen" not in by_loc["xpath=//h1[normalize-space()='Optics Shop']"]
    # The form sits below a tall spacer, so it is listed but flagged for scrolling.
    assert by_loc["css=#email"]["offscreen"] is True
    assert by_loc["xpath=//button[normalize-space()='Sign in']"]["offscreen"] is True
    # Chrome's accessibility mirror of the heading is replaced; the WebView itself stays, labelled
    # with the page title, as the container to scroll.
    assert [element["act"] for element in elements if element["label"] == "Optics Shop"] == [["scroll"], []]


def test_full_screen_elements_keep_the_webview_to_scroll(tmp_path, emulator, order_link):
    project = _project(tmp_path, emulator, order_link, [
        "Assert Presence,css=#email,20",
        "Get Screen Elements",
    ])

    assert run_project(project, use_printer=False) is True
    elements = json.loads((tmp_path / "execution_output" / "interactable_elements.json").read_text(encoding="utf-8"))
    # The page's html and body cover the native WebView, which must stay as the target to scroll.
    assert [element["extra"]["class"] for element in elements
            if element.get("xpath", "").startswith("//android.webkit.WebView")
            and element["extra"].get("class") == "android.webkit.WebView"] == ["android.webkit.WebView"]
    assert any(element.get("loc") == "css=#email" for element in elements)


@pytest.fixture
def browser_session_flags(emulator):
    yield
    # Chrome keeps a browser session's switches for its later launches.
    _adb(emulator, "shell", "am", "force-stop", CHROME)
    _adb(emulator, "shell", "am", "clear-debug-app")
    _adb(emulator, "shell", "rm", "-f", "/data/local/tmp/chrome-command-line")


def test_web_locators_act_on_a_chrome_page_android_does_not_list(tmp_path, emulator, site, browser_session_flags):
    project = _write(
        tmp_path,
        CONFIG.format(url=APPIUM_URL, udid=emulator, browser=UNLISTED_PAGE),
        "test_case,test_step\nSuite Setup,Open Page\nSign In,Journey\n",
        [
            "module_name,module_step,param_1,param_2",
            f"Open Page,Launch App,{site}/",
            "Journey,Assert Presence,css=#email,20",
            "Journey,Enter Text,css=#email,ava@example.com",
            "Journey,Press Element,//button[@type='submit']",
            "Journey,Assert Visibility,css=#welcome,10",
            "Journey,Assert Presence,\"//p[normalize-space()='Welcome, ava@example.com']\",10",
        ],
    )

    assert run_project(project, use_printer=False) is True
    screen = (tmp_path / "execution_output" / "page_sources_log.xml").read_text(encoding="utf-8")
    # A Chrome that ignores the switch lists the page, and then the journey says nothing about this path.
    assert "compositor_view_holder" in screen
    assert "android.webkit.WebView" not in screen


CHROME_SESSION = """\
        browserName: Chrome
"""


def _frames_project(tmp_path, emulator, site, steps):
    return _write(
        tmp_path,
        CONFIG.format(url=APPIUM_URL, udid=emulator, browser=CHROME_SESSION),
        "test_case,test_step\nSuite Setup,Open Page\nFrames,Journey\n",
        [
            "module_name,module_step,param_1,param_2",
            f"Open Page,Launch App,{site}/frames.html",
            "Journey,Assert Presence,css=#top-pay,20",
            *(f"Journey,{step}" for step in steps),
        ],
    )


def test_web_locators_act_inside_nested_iframes(tmp_path, emulator, site, browser_session_flags):
    terms = 'frame=#checkout >> frame=css=iframe[title=""Terms >> conditions""]'
    project = _frames_project(tmp_path, emulator, site, [
        # Without frame=, a lookup goes through the top document, then each frame; the checkout frame is below the fold.
        "Enter Text,css=#card,4242",
        "Press Element,css=#top-pay",
        "Assert Presence,//p[@id='status' and normalize-space()='Top pay pressed'],10",
        "Press Element,frame=#checkout >> css=#pay",
        "Assert Presence,frame=#checkout >> //p[normalize-space()='Paid with 4242'],10",
        # The nested frame's #accept, not the hidden frame's copy.
        "Press Element,css=#accept",
        f"Assert Presence,\"{terms} >> //p[normalize-space()='Terms accepted']\",10",
    ])

    assert run_project(project, use_printer=False) is True


def test_a_hidden_iframe_holds_elements_but_shows_none(tmp_path, emulator, site, browser_session_flags):
    present = _frames_project(tmp_path / "present", emulator, site, ["Assert Presence,frame=#hidden-frame >> css=#accept,5"])
    visible = _frames_project(tmp_path / "visible", emulator, site, ["Assert Visibility,frame=#hidden-frame >> css=#accept,5"])
    pressed = _frames_project(tmp_path / "pressed", emulator, site, ["Press Element,frame=#hidden-frame >> css=#accept"])

    assert run_project(present, use_printer=False) is True
    assert run_project(visible, use_printer=False) is False
    assert run_project(pressed, use_printer=False) is False


def test_screen_elements_list_framed_elements_with_their_frame_steps(tmp_path, emulator, site, browser_session_flags):
    project = _frames_project(tmp_path, emulator, site, ["Get Interactive Elements,compact=true"])

    assert run_project(project, use_printer=False) is True
    elements = json.loads((tmp_path / "execution_output" / "interactable_elements.json").read_text(encoding="utf-8"))
    by_loc = {element.get("loc"): element for element in elements}
    assert by_loc["frame=css=#checkout >> css=#pay"]["offscreen"] is True
    nested = [loc for loc in by_loc if loc and loc.endswith(" >> css=#accept")]
    # The title holds " >> ", so the nested frame step keeps the quoted selector whole; the hidden frame is not listed.
    assert nested == ['frame=css=#checkout >> frame=css=iframe[title="Terms >> conditions"] >> css=#accept']
