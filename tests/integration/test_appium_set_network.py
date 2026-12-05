"""Set Network on an Android emulator: the device goes offline and back online, and the session's end restores it."""
import time

import pytest

from optics_framework.optics import Optics
from tests.integration.android_emulator import APPIUM_URL, adb

pytestmark = pytest.mark.black_box


def _network(serial):
    """The device's radios as its settings hold them, and whether Android has a network to send through."""
    radios = {name: adb(serial, "shell", "settings", "get", "global", key).strip()
              for name, key in (("airplane", "airplane_mode_on"), ("wifi", "wifi_on"), ("data", "mobile_data"))}
    default = next((line for line in adb(serial, "shell", "dumpsys", "connectivity").splitlines()
                    if "Active default network" in line), "")
    return {**radios, "connected": bool(default) and not default.rstrip().endswith("none")}


def _until(serial, connected, deadline_s=30.0):
    """The device's network once Android has, or has no longer, a network, or as it is when the deadline passes."""
    deadline = time.monotonic() + deadline_s
    while True:
        network = _network(serial)
        if network["connected"] is connected or time.monotonic() > deadline:
            return network
        time.sleep(0.5)


def test_the_phone_goes_offline_and_back_and_ends_the_session_as_it_started(tmp_path, emulator):
    before = _network(emulator)
    if not before["connected"]:
        pytest.skip(f"{emulator} has no network to cut")
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": APPIUM_URL, "capabilities": {
            "platformName": "Android", "automationName": "UiAutomator2", "udid": emulator,
            "appPackage": "com.android.settings", "appActivity": ".Settings",
        }}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    try:
        optics.launch_app()
        optics.set_network("offline")
        offline = _until(emulator, connected=False)
        optics.set_network("online")
        online = _until(emulator, connected=True)
        optics.set_network("offline")
        _until(emulator, connected=False)
    finally:
        optics.quit()
    after = _until(emulator, connected=True)

    assert offline == {"airplane": "0", "wifi": "0", "data": "0", "connected": False}
    assert online == {**before, "airplane": "0", "connected": True}
    assert after == before
