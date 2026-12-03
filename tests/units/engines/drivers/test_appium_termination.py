from unittest.mock import MagicMock, PropertyMock

import pytest

from optics_framework.engines.drivers.appium import Appium


def _make_appium(driver: MagicMock) -> Appium:
    appium = Appium.__new__(Appium)
    appium.driver = driver
    appium.event_sdk = MagicMock()
    return appium


def test_terminate_normal_captures_event_clears_driver_and_flushes():
    driver = MagicMock()
    driver.session_id = "sess-1"
    appium = _make_appium(driver)

    appium.terminate(event_name="session_end")

    appium.event_sdk.capture_event.assert_called_once_with("session_end")
    driver.quit.assert_called_once()
    assert appium.driver is None
    appium.event_sdk.send_all_events.assert_called_once()


def test_terminate_when_quit_raises_clears_driver_flushes_events_and_propagates():
    driver = MagicMock()
    driver.session_id = "sess-2"
    driver.quit.side_effect = ConnectionError("simulated closed connection")
    appium = _make_appium(driver)

    with pytest.raises(ConnectionError, match="simulated closed connection"):
        appium.terminate(event_name="session_end")

    assert appium.driver is None
    appium.event_sdk.capture_event.assert_called_once_with("session_end")
    appium.event_sdk.send_all_events.assert_called_once()


def test_terminate_repeated_after_failed_quit_is_noop():
    driver = MagicMock()
    driver.session_id = "sess-3"
    driver.quit.side_effect = ConnectionError("simulated closed connection")
    appium = _make_appium(driver)

    with pytest.raises(ConnectionError):
        appium.terminate()

    # Second call must not retry the stale driver.
    appium.terminate()

    driver.quit.assert_called_once()
    assert appium.driver is None


def test_terminate_event_flush_failure_does_not_mask_quit_exception():
    driver = MagicMock()
    driver.session_id = "sess-4"
    driver.quit.side_effect = ConnectionError("quit failed")
    appium = _make_appium(driver)
    appium.event_sdk.send_all_events.side_effect = RuntimeError("flush failed")

    with pytest.raises(ConnectionError, match="quit failed"):
        appium.terminate()

    assert appium.driver is None
    appium.event_sdk.send_all_events.assert_called_once()


def test_terminate_event_flush_failure_propagates_when_quit_succeeds():
    driver = MagicMock()
    driver.session_id = "sess-5"
    appium = _make_appium(driver)
    appium.event_sdk.send_all_events.side_effect = RuntimeError("flush failed")

    with pytest.raises(RuntimeError, match="flush failed"):
        appium.terminate()

    assert appium.driver is None
    driver.quit.assert_called_once()


def test_terminate_when_session_id_raises_still_cleans_up():
    driver = MagicMock()
    type(driver).session_id = PropertyMock(side_effect=RuntimeError("session dead"))
    appium = _make_appium(driver)

    appium.terminate()

    driver.quit.assert_called_once()
    assert appium.driver is None
    appium.event_sdk.send_all_events.assert_called_once()
