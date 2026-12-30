"""A fallback skips a failed session, but a failed call can recover."""
import asyncio
from unittest.mock import Mock

import pytest

from optics_framework.common.async_utils import run_async
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.session_manager import Session


@pytest.mark.parametrize("code", [Code.E0102, Code.E0106])
def test_unavailable_instance_skipped_across_keywords_and_routes(code):
    unavailable, healthy = Mock(), Mock()
    unavailable.launch.side_effect = OpticsError(code)
    fallback = InstanceFallback([unavailable, healthy])

    assert fallback.launch() is healthy.launch.return_value
    assert fallback.read() is healthy.read.return_value
    assert fallback.active_instance is healthy
    unavailable.read.assert_not_called()
    with fallback.routed_to(unavailable), pytest.raises(OpticsError) as caught:
        fallback.read()
    assert caught.value.code == code
    assert fallback.active_instance is healthy
    assert fallback.read() is healthy.read.return_value
    unavailable.read.assert_not_called()

    fallback.end_session()
    with pytest.raises(OpticsError) as ended:
        fallback.read()
    assert ended.value.code == Code.E0106
    assert InstanceFallback([unavailable]).read() is unavailable.read.return_value


@pytest.mark.parametrize("error", [TimeoutError(), OpticsError(Code.E0201)])
def test_call_failure_is_retried(error):
    first, second = Mock(), Mock()
    first.read.side_effect = [error, "recovered"]
    fallback = InstanceFallback([first, second])
    assert fallback.read() is second.read.return_value
    assert fallback.read() == "recovered"


def test_all_unavailable_keeps_failing_without_reconnecting():
    driver = Mock()
    failure = OpticsError(Code.E0102)
    driver.launch.side_effect = failure
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError) as first:
        fallback.launch()
    assert first.value is failure
    assert fallback.active_instance is None
    with pytest.raises(OpticsError) as later:
        fallback.launch()
    assert later.value.code == Code.E0102
    driver.launch.assert_called_once()


def test_driver_recognizes_its_own_session_failure():
    class Driver:
        @staticmethod
        def is_dead_session_error(error):
            return isinstance(error, ConnectionError)

        def read(self):
            raise ConnectionError

    healthy = Mock()
    fallback = InstanceFallback([Driver(), healthy])
    assert fallback.read() is healthy.read.return_value
    assert fallback.launch() is healthy.launch.return_value
    with fallback.routed_to(fallback.instances[0]), pytest.raises(OpticsError) as caught:
        fallback.read()
    assert caught.value.code == Code.E0106


def test_operation_budget_timeout_does_not_disable_driver():
    driver = Mock()
    pending = asyncio.Event().wait()
    with pytest.raises(OpticsError) as timeout:
        run_async(pending, timeout=0)
    assert timeout.value.code == Code.E0102
    driver.is_element_enabled.side_effect = [timeout.value, True]
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError) as first:
        fallback.is_element_enabled()
    assert first.value is timeout.value
    assert fallback.is_element_enabled() is True


def test_launch_timeout_still_disables_driver():
    driver = Mock()
    driver.launch_app.side_effect = OpticsError(Code.E0102, cause=TimeoutError())
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError):
        fallback.launch_app()
    with pytest.raises(OpticsError):
        fallback.read()
    driver.read.assert_not_called()


def test_explicit_launch_can_restore_a_lost_session():
    driver = Mock()
    driver.go_back.side_effect = [OpticsError(Code.E0106), "ok"]
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError):
        fallback.go_back()
    with pytest.raises(OpticsError):
        fallback.go_back()
    driver.go_back.assert_called_once()
    assert fallback.launch_app() is driver.launch_app.return_value
    assert fallback.go_back() == "ok"


@pytest.mark.parametrize("method", ["terminate", "force_terminate_app"])
def test_terminate_still_reaches_the_failed_resource_owner(method):
    owner, other = Mock(), Mock()
    owner.read.side_effect = OpticsError(Code.E0106)
    fallback = InstanceFallback([owner, other])
    assert fallback.read() is other.read.return_value
    getattr(fallback, method)()
    getattr(owner, method).assert_called_once()
    getattr(other, method).assert_not_called()
    assert fallback.read() is other.read.return_value
    owner.read.assert_called_once()


@pytest.mark.parametrize("method", ["launch_app", "launch_other_app"])
def test_explicit_launch_rechecks_a_startup_failure(method):
    driver = Mock()
    launch = getattr(driver, method)
    launch.side_effect = [OpticsError(Code.E0102), "started"]
    fallback = InstanceFallback([driver])
    retry = getattr(fallback, method)
    with pytest.raises(OpticsError):
        retry("app")
    with pytest.raises(OpticsError):
        fallback.read()
    driver.read.assert_not_called()
    assert retry("app") == "started"
    assert fallback.read() is driver.read.return_value


def test_fresh_isolated_case_restores_the_only_driver(monkeypatch):
    session = Session.__new__(Session)
    session.device = None
    monkeypatch.setattr(session, "on_device", lambda call: call())
    driver = Mock()
    driver.read.side_effect = [OpticsError(Code.E0106), "fresh"]
    session.driver = InstanceFallback([driver])
    with pytest.raises(OpticsError):
        session.driver.read()
    assert session.driver.active_instance is None
    session.start_isolated_case(None)
    driver.start_isolated_case.assert_called_once()
    assert session.driver.read() == "fresh"

    session.driver = InstanceFallback([driver, Mock()])
    with pytest.raises(OpticsError) as caught:
        session.start_isolated_case(None)
    assert caught.value.__cause__.code == Code.E0501
    driver.start_isolated_case.assert_called_once()


def test_wrapped_session_classifier_handles_cause_cycles():
    class Driver:
        @staticmethod
        def is_dead_session_error(error):
            return isinstance(error, ConnectionError)

        def __init__(self, error):
            self.read = Mock(side_effect=[error, "recovered"])

    outer, inner = RuntimeError("outer"), ValueError("inner")
    outer.__cause__, inner.__cause__ = inner, outer
    driver, healthy = Driver(outer), Mock()
    fallback = InstanceFallback([driver, healthy])
    assert fallback.read() is healthy.read.return_value
    assert fallback.read() == "recovered"

    inner.__cause__ = ConnectionError("driver disconnected")
    driver.read.reset_mock()
    driver.read.side_effect = [outer, "must not be called"]
    assert fallback.read() is healthy.read.return_value
    assert fallback.read() is healthy.read.return_value
    driver.read.assert_called_once()


def test_failed_local_selenium_start_is_skipped_until_explicit_launch(monkeypatch):
    from selenium.common.exceptions import SessionNotCreatedException
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK
    from optics_framework.engines.drivers.selenium import SeleniumDriver

    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    constructor = Mock(side_effect=SessionNotCreatedException("cannot start browser"))
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", constructor)
    healthy = Mock()
    fallback = InstanceFallback([driver, healthy])
    fallback.launch_app()
    assert id(driver) in fallback.unavailable
    assert fallback.get_driver_session_id() is healthy.get_driver_session_id.return_value
    constructor.assert_called_once()
    assert fallback.active_instance is healthy
    recovered = Mock()
    constructor.side_effect = None
    constructor.return_value = recovered
    fallback.launch_app()
    assert fallback.active_instance is driver
    assert id(driver) not in fallback.unavailable
    assert constructor.call_count == 2
