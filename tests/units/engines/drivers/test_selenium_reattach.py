import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver


def test_a_remote_caller_reattaches_only_where_its_session_could_start(monkeypatch):
    monkeypatch.delenv("OPTICS_DRIVER_ALLOWED_HOSTS", raising=False)
    driver = SeleniumDriver({"url": "http://169.254.169.254:4444", "capabilities": {"browserName": "chrome"}},
                            event_sdk=EventSDK(ConfigHandler(Config(remote_caller=True))))

    with pytest.raises(OpticsError) as started:
        driver.start_session()
    with pytest.raises(OpticsError) as reattached:
        driver.reattach({"reattach_handle": "browser-1"})

    assert (started.value.code, reattached.value.code) == (Code.E0501, Code.E0501)
    assert driver.get_driver_session_id() is None
