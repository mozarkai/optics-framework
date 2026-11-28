"""A devices project of two phones, run on Appium servers that the test owns."""
import threading

import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.helper.execute import run_project
from tests.units.fake_appium import AppiumServer

pytestmark = pytest.mark.black_box

PHONE = ("  {name}:\n    driver_sources:\n      - appium: {{enabled: true, url: 'http://appium.test:4723', capabilities: "
         "{{platformName: Android, udid: {name}, appPackage: com.example.ride, appActivity: .Main}}}}\n")
MODULES = "module_name,module_step,param_1\nOpen,Launch App\nWait,Sleep,3\n"


@pytest.fixture
def phones(tmp_path, monkeypatch):
    """A project of PH1 and PH2 and the server of each; the returned function writes its test case rows and runs it."""
    servers = {name: AppiumServer() for name in ("PH1", "PH2")}

    def remote(server_url, options=None, **rest):
        return servers[options.to_capabilities()["appium:udid"]].remote(server_url, options=options, **rest)
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    (tmp_path / "config.yaml").write_text(
        "elements_sources:\n  - appium_find_element: {enabled: true}\ndevices:\n" + "".join(PHONE.format(name=name) for name in servers))
    (tmp_path / "modules.csv").write_text(MODULES)

    def run(rows):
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
