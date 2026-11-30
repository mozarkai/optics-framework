"""A devices project of two phones, run on Appium servers that the test owns."""
import signal
import threading
from xml.etree import ElementTree

import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.common.eventSDK import EventSDK
from optics_framework.helper.execute import run_project
from tests.units.fake_appium import AppiumServer

pytestmark = pytest.mark.black_box

PHONE = ("  {name}:\n    driver_sources:\n      - appium: {{enabled: true, url: 'http://appium.test:4723', capabilities: "
         "{{platformName: Android, udid: {name}, appPackage: com.example.ride, appActivity: .Main{more}}}}}\n")
MODULES = ("module_name,module_step,param_1,param_2,param_3\nOpen,Launch App\nWait,Sleep,3\n"
           "Open Pay,Launch App,com.example.pay,.Pay,pay_opened\nOpen Twice,Launch App\nOpen Twice,Launch App\n"
           "Open After Pay,Launch Other App,com.example.pay\nOpen After Pay,Launch App\n")
ONE_PHONE = ("driver_sources:\n  - appium: {enabled: true, url: 'http://appium.test:4723', capabilities: "
             "{platformName: Android, udid: PH1, appPackage: com.example.ride, appActivity: .Main}}\n")


@pytest.fixture
def phones(tmp_path, monkeypatch):
    """A project of PH1 and PH2 and the server of each; the returned function writes its test case rows and runs it."""
    servers = {name: AppiumServer() for name in ("PH1", "PH2")}

    def remote(server_url, options=None, **rest):
        return servers[options.to_capabilities()["appium:udid"]].remote(server_url, options=options, **rest)
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    (tmp_path / "modules.csv").write_text(MODULES)

    def run(rows, ph1=""):
        (tmp_path / "config.yaml").write_text("elements_sources:\n  - appium_find_element: {enabled: true}\ndevices:\n" + "".join(
            PHONE.format(name=name, more=ph1 if name == "PH1" else "") for name in servers))
        (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\n" + "".join(",".join(row) + "\n" for row in rows))
        return run_project(str(tmp_path), use_printer=False)
    return servers, run


WAIT_ON_PH1 = [("Suite Setup", "Open", "PH1"), ("Suite Setup", "Open", "PH2"), ("Ride", "Wait", "PH1")]


def _window_reads(servers, monkeypatch, answer=None):
    """The thread of each window-size read that a phone gets, while a phone that waits one second counts as idle."""
    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "1")
    threads = {name: [] for name in servers}

    def read(name):
        threads[name].append(threading.current_thread().name)
        return answer() if answer else None
    for name, server in servers.items():
        server.answers["get_window_size"] = lambda name=name: read(name)
    return threads


def test_a_phone_that_waits_for_its_turn_gets_a_command_and_the_phone_in_use_gets_none(phones, monkeypatch):
    servers, run = phones
    threads = _window_reads(servers, monkeypatch)
    assert run(WAIT_ON_PH1) is True
    assert ["optics-idle-devices" in threads[name] for name in ("PH1", "PH2")] == [False, True]


def test_a_waiting_phone_whose_session_is_gone_gets_one_command_and_the_run_goes_on(phones, monkeypatch):
    servers, run = phones

    def gone():
        raise InvalidSessionIdException("the session is gone")
    threads = _window_reads(servers, monkeypatch, answer=gone)
    assert (run(WAIT_ON_PH1), threads["PH2"].count("optics-idle-devices")) == (True, 1)


def _commands(servers, monkeypatch):
    """Each command that a phone gets, in the order of the run, and the events that the run captures."""
    order, events = [], []
    for name, server in servers.items():
        def received(command, *args, name=name, answer=server.received):
            order.append((name, command))
            return answer(command, *args)
        server.received = received
    monkeypatch.setattr(EventSDK, "capture_event", lambda self, event, **_: events.append(event))
    return order, events


def _opens(server):
    """How the phone was told to open an app: the commands, without their arguments' wait flag."""
    return [(command, args[0]["intent"] if isinstance(args[0], dict) else args[0])
            for command, *args in server.commands("terminate_app", "mobile: startActivity", "activate_app")]


def test_every_phone_of_the_run_has_its_session_before_the_first_step(phones, monkeypatch):
    servers, run = phones
    order, _ = _commands(servers, monkeypatch)
    assert run([("Ride", "Wait", "PH1"), ("Ride", "Open", "PH2")]) is True
    assert order[:2] == [("PH1", "new_session"), ("PH2", "new_session")]


RESTART = [("terminate_app", "com.example.ride"), ("mobile: startActivity", "com.example.ride/.Main")]


@pytest.mark.parametrize(("module", "ph1", "opens", "events"), [
    ("Open", "", RESTART, []),
    ("Open Pay", "", [("terminate_app", "com.example.pay"), ("mobile: startActivity", "com.example.pay/.Pay")], ["pay_opened"]),
    ("Open Twice", "", [*RESTART, ("activate_app", "com.example.ride")], []),
    ("Open After Pay", "", [("activate_app", "com.example.pay"), ("activate_app", "com.example.ride")], []),
    ("Open", ", autoWebview: true", [], []),
], ids=["the app of the config", "another app, with its activity and its event", "a second launch only brings the app to the front",
        "after Launch Other App the app only comes to the front", "a session that starts in a web page keeps its app running"])
def test_the_first_launch_on_a_connected_phone_does_what_a_session_start_does(phones, monkeypatch, module, ph1, opens, events):
    servers, run = phones
    _, captured = _commands(servers, monkeypatch)
    assert run([("Ride", module, "PH1"), ("Ride", "Wait", "PH2")], ph1=ph1) is True
    assert (_opens(servers["PH1"]), captured) == (opens, events)


@pytest.mark.parametrize(("ph1", "unlocks"), [("", ["mobile: unlock"]), (", skipUnlock: true", [])],
                         ids=["a locked screen is unlocked", "skipUnlock leaves it locked"])
def test_the_first_launch_on_a_connected_phone_unlocks_its_screen_as_a_session_start_does(phones, ph1, unlocks):
    servers, run = phones
    servers["PH1"].answers["mobile: isLocked"] = True
    assert run([("Ride", "Open", "PH1"), ("Ride", "Wait", "PH2")], ph1=ph1) is True
    opened = [command for command, *_ in servers["PH1"].commands("mobile: unlock", "mobile: startActivity")]
    assert opened == [*unlocks, "mobile: startActivity"]


def test_the_first_launch_on_a_connected_phone_fails_when_its_app_does_not_come_to_the_front(phones, tmp_path, monkeypatch):
    servers, run = phones
    monkeypatch.setattr("optics_framework.engines.drivers.appium._LAUNCH_SETTLE_S", 0)
    servers["PH1"].answers["current_package"] = "com.android.launcher"
    assert run([("Ride", "Open", "PH1"), ("Ride", "Wait", "PH2")]) is False
    failure = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase/failure")
    assert (failure.get("code"), "'com.android.launcher' is in front" in failure.get("message")) == ("E0401", True)


def test_the_first_launch_on_a_session_that_optics_attached_to_keeps_its_app_running(phones, monkeypatch):
    servers, run = phones
    # The driver attaches with a subclass of the client, so the client is the class of PH1's server.
    monkeypatch.setattr(appium_webdriver, "Remote", servers["PH1"].remote)
    _, captured = _commands(servers, monkeypatch)
    assert run([("Ride", "Open Pay", "PH1")], ph1=", 'appium:sessionId': running") is True
    assert (_opens(servers["PH1"]), captured) == ([("activate_app", "com.example.pay")], ["pay_opened"])


@pytest.mark.parametrize(("steps", "app", "opens", "events"), [
    (["Wait", "Open Pay", "Open Pay"], ("com.example.pay", ".Pay"), [("activate_app", "com.example.pay")], ["pay_opened"]),
    (["Open After Pay"], ("com.example.ride", ".Main"), [("activate_app", "com.example.pay"), ("activate_app", "com.example.ride")], []),
], ids=["at its first Launch App, for the app of that step", "at a Launch Other App, and then Launch App only brings the app to the front"])
def test_a_project_with_no_devices_block_starts_its_session_as_before(phones, tmp_path, monkeypatch, steps, app, opens, events):
    servers, _ = phones
    (tmp_path / "config.yaml").write_text("elements_sources:\n  - appium_find_element: {enabled: true}\n" + ONE_PHONE)
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\n" + "".join(f"Ride,{step}\n" for step in steps))
    _, captured = _commands(servers, monkeypatch)
    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "not a number")
    assert run_project(str(tmp_path), use_printer=False) is True
    session = servers["PH1"].commands("new_session")[0][1]
    assert ((session["appium:appPackage"], session["appium:appActivity"]), _opens(servers["PH1"]), captured) == (app, opens, events)


def test_a_phone_that_cannot_connect_stops_the_run_and_ends_the_session_of_the_other(phones, tmp_path, monkeypatch):
    servers, run = phones
    servers["PH2"].answers["new_session"] = WebDriverException("the device is not there")
    order, _ = _commands(servers, monkeypatch)
    assert run([("Ride", "Open", "PH1"), ("Ride", "Open", "PH2")]) is False
    error = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase/error")
    assert ([command for name, command in order if name == "PH1"], "Device PH2 did not connect" in error.get("message")) == (
        ["new_session", "quit"], True)


def test_two_devices_that_get_one_phone_from_the_server_stop_the_run_before_any_step(phones, tmp_path, monkeypatch):
    servers, run = phones
    for server in servers.values():
        server.device = {"deviceUDID": "R1"}
    order, _ = _commands(servers, monkeypatch)
    assert run([("Ride", "Open", "PH1"), ("Ride", "Open", "PH2")]) is False
    error = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase/error")
    assert ([command for _, command in order], "Device PH2 did not connect: the server gave it the phone of PH1" in error.get("message")) == (
        ["new_session", "new_session", "quit", "quit"], True)


@pytest.mark.parametrize(("starts", "ended"), [(True, [("PH1", "quit")]), (False, [])],
                         ids=["and then ends it", "and stops the run when it does not start"])
def test_a_stop_while_a_session_starts_waits_for_that_session_and_reports_each_test_case_as_not_run(phones, tmp_path, monkeypatch, starts, ended):
    servers, run = phones

    def new_session(_capabilities):
        signal.raise_signal(signal.SIGINT)
        if not starts:
            raise WebDriverException("the device is not there")
    servers["PH1"].answers["new_session"] = new_session
    order, _ = _commands(servers, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        run([("Ride", "Open", "PH1"), ("Ride", "Open", "PH2")])
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    assert (order, [(case.get("name"), case.get("status")) for case in report.iter("testcase")]) == (
        [("PH1", "new_session"), *ended], [("Ride", "NOT_RUN")])


def test_a_stop_while_a_phone_connects_ends_the_session_of_the_other(phones):
    servers, run = phones
    servers["PH2"].answers["new_session"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        run([("Ride", "Open", "PH1"), ("Ride", "Open", "PH2")])
    assert servers["PH1"].commands("new_session", "quit")[1:] == [("quit",)]
