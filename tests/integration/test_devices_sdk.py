"""A Python script that drives the devices of a devices block through one Optics object."""
import pathlib
import threading
import time

import pytest
import yaml
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer
from tests.units.popup_helpers import rule_dict

pytestmark = pytest.mark.black_box

STORE = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()
BROWSER = {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]}
RIDERS = {
    "elements_sources": [{"playwright_find_element": {"enabled": True}}],
    "devices": {device: {**BROWSER, "values": {"email": email}}
                for device, email in [("PH1", "rider@example.com"), ("PH2", "driver@example.com")]},
}
PHONES = {
    "elements_sources": [{"appium_find_element": {"enabled": True}}],
    "devices": {device: {"driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": {
        "platformName": "Android", "udid": device, "appPackage": "com.example.ride", "appActivity": ".Main"}}}]}
        for device in ("PH1", "PH2")},
}
KEEP_ALIVE = "optics-idle-devices"
API = pathlib.Path(__file__).parents[1] / "mock_servers" / "api.yaml"


def _by_handle(optics, device):
    return optics.device(device)


def _by_use_device(optics, device):
    optics.use_device(device)
    return optics


@pytest.fixture
def riders():
    optics = Optics(RIDERS)
    yield optics
    optics.quit()


@pytest.mark.parametrize("on", [_by_handle, _by_use_device], ids=["optics.device", "Use Device"])
def test_a_script_drives_two_browsers_with_their_own_values_and_one_store(riders, on):
    with pytest.raises(OpticsError) as bare:
        riders.launch_app(STORE)
    for device in ("PH1", "PH2"):
        on(riders, device).launch_app(STORE)
        on(riders, device).enter_text("#email", "${email}")
    on(riders, "PH1").enter_text("#password", "secret")
    on(riders, "PH1").press_element("Sign in")
    on(riders, "PH1").get_text("#welcome p", store_as="greeting")
    on(riders, "PH2").enter_text("#password", "${greeting}, ${unknown}")
    typed = [on(riders, device).get_text(field) for device, field in [("PH1", "#email"), ("PH2", "#email"), ("PH2", "#password")]]
    with pytest.raises(OpticsError) as held:
        riders.add_element("email", "someone@example.com")
    riders.use_device("PH2")
    chosen = (riders.device("PH1").get_text("#email"), riders.get_text("#email"))
    assert (bare.value.code, "This setup has devices PH1, PH2" in bare.value.message, held.value.code) == (Code.E0501, True, Code.E0403)
    assert (typed, chosen) == (
        ["rider@example.com", "driver@example.com", "Welcome, rider@example.com, ${unknown}"],
        ("rider@example.com", "driver@example.com"))


@pytest.fixture
def servers(monkeypatch):
    """The Appium server of PH1 and of PH2."""
    servers = {name: AppiumServer() for name in ("PH1", "PH2")}

    def remote(server_url, options=None, **rest):
        return servers[options.to_capabilities()["appium:udid"]].remote(server_url, options=options, **rest)
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    return servers


def _until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


def test_each_phone_gets_keep_alive_commands_while_the_script_waits_and_none_while_its_keyword_runs(servers, monkeypatch):
    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "1")
    reads = {name: [] for name in servers}
    for name, server in servers.items():
        server.answers["get_window_size"] = lambda name=name: reads[name].append(threading.current_thread().name)
    during = []

    def press(_keycode):
        # The key press lasts until PH2, which waits, gets a keep-alive command: by then PH1 would have got one too.
        at_start, waiting = len(reads["PH1"]), reads["PH2"].count(KEEP_ALIVE)
        during.extend([_until(lambda: reads["PH2"].count(KEEP_ALIVE) > waiting), reads["PH1"][at_start:]])
    servers["PH1"].answers["press_keycode"] = press
    optics = Optics(PHONES)
    try:
        optics.device("PH1").press_keycode("4")
        after = len(reads["PH1"])
        assert (during, _until(lambda: KEEP_ALIVE in reads["PH1"][after:])) == ([True, []], True)
    finally:
        optics.quit()


def _screen(*nodes):
    return ('<hierarchy><android.widget.FrameLayout package="com.example.ride" bounds="[0,0][1000,2000]">'
            + "".join(nodes) + "</android.widget.FrameLayout></hierarchy>")


RIDE = _screen('<android.widget.TextView resource-id="com.example.ride:id/code" text="4711" bounds="[100,100][900,200]"/>')
RATE_US = _screen('<android.widget.TextView text="Rate us" bounds="[100,100][900,200]"/>',
                  '<android.widget.Button text="Maybe Later" bounds="[100,300][500,400]"/>')


def test_apis_error_definitions_and_popup_rules_added_after_setup_reach_every_phone(servers, mock_api_server, tmp_path):
    collection = yaml.safe_load(API.read_text(encoding="utf-8"))
    collection["api"]["collections"]["mock"]["base_url"] = mock_api_server
    apis = tmp_path / "api.yaml"
    apis.write_text(yaml.safe_dump(collection), encoding="utf-8")
    servers["PH1"].page, servers["PH2"].page = RIDE, RATE_US
    servers["PH2"].answers["tap"] = lambda _positions: setattr(servers["PH2"], "page", RIDE)
    optics = Optics(PHONES)
    try:
        optics.add_api(str(apis))
        optics.add_error_definitions({"RATE": {"match_string": "rate us"}})
        optics.add_popup_rules([rule_dict()])
        optics.device("PH1").invoke_api("mock.token")
        optics.device("PH2").invoke_api("mock.sendotp")
        errors = [[found["error_code"] for found in optics.device(device).capture_and_detect()] for device in ("PH1", "PH2")]
        codes = [optics.device(device).get_text("id:code") for device in ("PH1", "PH2")]
        sent = optics.device("PH1").get_element_value("txnType")
    finally:
        optics.quit()
    taps = {name: server.commands("tap") for name, server in servers.items()}
    assert (sent, errors, codes, taps) == (
        ["GEN"], [[], ["RATE"]], ["4711", "4711"], {"PH1": [], "PH2": [("tap", [(300, 350)])]})


@pytest.mark.parametrize("refused, sources, error, sessions", [
    ("PH2", [], "Device PH2 did not connect", {"PH1": ["new_session", "quit"], "PH2": ["new_session"]}),
    (None, [{"no_such_source": {"enabled": True}}], "no_such_source",
     {"PH1": ["new_session", "quit"], "PH2": ["new_session", "quit"]}),
], ids=["a phone that cannot connect", "an element source that cannot load"])
def test_a_setup_that_fails_ends_the_session_of_every_phone(servers, refused, sources, error, sessions):
    if refused:
        servers[refused].answers["new_session"] = WebDriverException("the device is not there")
    optics = Optics()
    with pytest.raises(OpticsError) as caught:
        optics.setup({**PHONES, "elements_sources": PHONES["elements_sources"] + sources})
    opened = {name: [command for command, *_ in server.commands("new_session", "quit")] for name, server in servers.items()}
    assert (error in str(caught.value), opened, optics.session_manager.sessions) == (True, sessions, {})
