"""Failure recording is best-effort and cannot prevent Appium teardown."""
from types import SimpleNamespace

import pytest

from tests.units.fake_appium import AppiumServer, appium_driver


@pytest.mark.parametrize("during", ["start", "stop"])
def test_recording_timeout_still_quits_the_session(tmp_path, monkeypatch, during):
    server = AppiumServer()
    remote = server.remote

    class RecordingRemote(remote):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.client_config = SimpleNamespace(timeout=300)

        def start_recording_screen(self, **kwargs):
            assert self.client_config.timeout == 10
            if during == "start":
                raise TimeoutError

        def stop_recording_screen(self):
            assert self.client_config.timeout == 10
            if during == "stop":
                raise TimeoutError

        def quit(self):
            assert self.client_config.timeout == 300
            super().quit()

    driver = appium_driver(monkeypatch, server, {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:appPackage": "in.app",
        "record_on_failure": True,
    })
    monkeypatch.setattr("appium.webdriver.Remote", RecordingRemote)
    finish = driver.start_run_artifacts(str(tmp_path))
    assert finish is not None
    driver.start_session()
    driver.terminate()
    assert server.commands("quit") == [("quit",)]
    assert driver.driver is None
    assert finish(True) == []
    assert not list(tmp_path.iterdir())
    assert "appium:record_on_failure" not in server.commands("new_session")[0][1]
