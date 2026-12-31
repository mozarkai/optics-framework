"""Press Keycode reads a written key the same way on each driver: the key it presses, or the refusal of a name it cannot press."""
import sys

import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import SENSITIVE_PREFIX
from optics_framework.engines.drivers.tn3270 import Tn3270
from optics_framework.engines.drivers.tn3270_transport import TnzTransport
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server
from tests.units.fake_appium import AppiumServer, started_driver

ANDROID = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "in.app",
    "appium:appActivity": ".Main",
}


def _android(monkeypatch, written):
    server = AppiumServer()
    started_driver(monkeypatch, server, ANDROID).press_keycode(written)
    return [code for _, code in server.commands("press_keycode")]


def _ble(monkeypatch, written):
    if sys.platform == "win32":
        pytest.skip("the fake dongle runs on a pty")
    pytest.importorskip("airhand")
    from airhand import _dongle
    from airhand.testing import FakeDongle

    from optics_framework.engines.drivers.ble import BLEDriver

    monkeypatch.setattr(_dongle, "HOST_WAIT_S", 0.5)
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    fake = FakeDongle()
    try:
        capabilities = {"port": fake.port, "platform": "android", "frame": {"width": 1080, "height": 2340}, "brightness": None}
        BLEDriver(config={"capabilities": capabilities}, event_sdk=EventSDK(ConfigHandler(Config()))).press_keycode(written)
        return [command for command in fake.commands if command[0] in ("key", "media")]
    finally:
        fake.unplug()


def _tn3270(monkeypatch, written):  # noqa: ARG001 - every driver is driven the same way
    pressed: list[str] = []

    class Terminal(TnzTransport):
        def send_aid(self, name):
            super().send_aid(name)
            pressed.append(name)

        def send_local_key(self, name):
            super().send_local_key(name)
            pressed.append(name)

    with MockTn3270Server(tn3270e=True) as server:
        caps = {"settle_quiet_ms": 30}
        driver = Tn3270({"url": server.url, "capabilities": caps}, event_sdk=EventSDK(ConfigHandler(Config())), transport_factory=Terminal)
        driver.launch_app()
        try:
            driver.press_keycode(written)
        finally:
            driver.terminate()
    return pressed


@pytest.mark.parametrize(("press", "written", "pressed"), [
    pytest.param(_android, "66", [66], id="Android, a keycode number"),
    pytest.param(_android, "<66>", [66], id="Android, an angle-bracketed keycode number"),
    pytest.param(_android, "KEYCODE_ENTER", [66], id="Android, an Android key name"),
    pytest.param(_android, "<enter>", [66], id="Android, an angle-bracketed name"),
    pytest.param(_android, "esc", [111], id="Android, a synonym"),
    pytest.param(_android, "KEYCODE_DPAD_LEFT", [21], id="Android, a D-pad key"),
    pytest.param(_android, "left", [21], id="Android, an arrow by its key name"),
    pytest.param(_android, "a", [29], id="Android, one character"),
    pytest.param(_android, "del", [112], id="Android, del deletes forward as on the other drivers"),
    pytest.param(_android, "KEYCODE_DEL", [67], id="Android, KEYCODE_DEL keeps Android's backspace"),
    pytest.param(_android, "KEYCODE_ZOOM_IN", [168], id="Android, a constant that keeps its KEYCODE_ prefix"),
    pytest.param(_android, "MENU", [82], id="Android, an Android key name without its prefix"),
    pytest.param(_android, "Entr", Code.E0403, id="Android, a misspelt name"),
    pytest.param(_android, "ctrl + a", Code.E0403, id="Android, a chord"),
    pytest.param(_android, "@: Entr ", Code.E0403, id="Android, a misspelt name marked secret"),
    pytest.param(_android, "@: ²", Code.E0403, id="Android, a digit that is not ASCII, marked secret"),
    pytest.param(_ble, "<enter>", [("key", "enter")], id="BLE, an angle-bracketed name"),
    pytest.param(_ble, "KEYCODE_ENTER", [("key", "enter")], id="BLE, an Android key name"),
    pytest.param(_ble, "esc", [("key", "escape")], id="BLE, a synonym"),
    pytest.param(_ble, "ctrl + a", [("key", "ctrl+a")], id="BLE, a chord with spaces"),
    pytest.param(_ble, "<ctrl>+<enter>", [("key", "ctrl+enter")], id="BLE, a chord of angle-bracketed names"),
    pytest.param(_ble, "ctrl+<a>", [("key", "ctrl+a")], id="BLE, a chord ending in an angle-bracketed character"),
    pytest.param(_ble, "del", [("key", "delete")], id="BLE, del deletes forward"),
    pytest.param(_ble, "KEYCODE_DEL", [("key", "backspace")], id="BLE, KEYCODE_DEL keeps Android's backspace"),
    pytest.param(_ble, "Entr", Code.E0403, id="BLE, a misspelt name"),
    pytest.param(_tn3270, "<enter>", ["ENTER"], id="TN3270, an angle-bracketed name"),
    pytest.param(_tn3270, "KEYCODE_ENTER", ["ENTER"], id="TN3270, an Android key name"),
    pytest.param(_tn3270, "esc", ["CLEAR"], id="TN3270, a synonym"),
    pytest.param(_tn3270, "Entr", Code.E0403, id="TN3270, a misspelt name"),
])
def test_press_keycode_presses_the_key_a_name_gives_or_refuses_it(monkeypatch, press, written, pressed):
    if isinstance(pressed, Code):
        with pytest.raises(OpticsError) as refused:
            press(monkeypatch, written)
        assert refused.value.code == pressed
        if written.startswith(SENSITIVE_PREFIX):
            assert written.removeprefix(SENSITIVE_PREFIX).strip() not in str(refused.value), "a secret is echoed"
    else:
        assert press(monkeypatch, written) == pressed
