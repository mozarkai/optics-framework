import json
from pathlib import Path
from unittest.mock import MagicMock

from selenium.common.exceptions import WebDriverException

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver


def _make_selenium(tmp_path: Path, driver: MagicMock) -> tuple[SeleniumDriver, EventSDK]:
    attr_file = tmp_path / "event_attributes.json"
    attr_file.write_text(json.dumps({"applicationName": "app", "appVersion": "1.0"}), encoding="utf-8")
    sdk = EventSDK(ConfigHandler(Config(event_attributes_json=str(attr_file))))
    sel = SeleniumDriver.__new__(SeleniumDriver)
    sel.event_sdk = sdk
    sel.driver = driver
    sel._clipboard_origins = {"https://example.com"}
    sel._clipboard_used = False
    sel._clipboard_site = "https://example.com"
    return sel, sdk


def test_terminate_captures_event_when_driver_quit_raises(tmp_path):
    driver = MagicMock()
    driver.quit.side_effect = WebDriverException("session deleted")
    sel, sdk = _make_selenium(tmp_path, driver)

    sel.terminate(event_name="session_end")

    assert [e.get("eventName") for e in sdk.all_events] == ["session_end"]
    assert sel.driver is None
    assert sel._clipboard_origins == set()
    assert sel._clipboard_used is False
    assert sel._clipboard_site is None


def test_terminate_captures_event_once_when_driver_quit_succeeds(tmp_path):
    driver = MagicMock()
    sel, sdk = _make_selenium(tmp_path, driver)

    sel.terminate(event_name="session_end")

    driver.quit.assert_called_once()
    assert [e.get("eventName") for e in sdk.all_events] == ["session_end"]
    assert sel.driver is None


def test_terminate_without_event_name_cleans_up_without_capturing_event(tmp_path):
    driver = MagicMock()
    sel, sdk = _make_selenium(tmp_path, driver)

    sel.terminate()

    driver.quit.assert_called_once()
    assert sdk.all_events == []
    assert sel.driver is None
