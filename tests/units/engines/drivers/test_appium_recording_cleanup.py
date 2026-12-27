"""Failure recording is best-effort and cannot prevent Appium teardown."""
import base64
from types import SimpleNamespace

import pytest

from optics_framework.common.error import Code, OpticsError

from tests.units.fake_appium import AppiumServer, appium_driver


@pytest.mark.parametrize("during", ["start", "stop"])
def test_recording_timeout_still_quits_the_session(tmp_path, monkeypatch, during):
    server = AppiumServer()
    remote = server.remote

    seen = []

    class RecordingRemote(remote):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.client_config = SimpleNamespace(timeout=300)

        def start_recording_screen(self, **kwargs):
            seen.append(("start", self.client_config.timeout))
            if during == "start":
                raise TimeoutError

        def stop_recording_screen(self):
            seen.append(("stop", self.client_config.timeout))
            if during == "stop":
                raise TimeoutError

        def quit(self):
            seen.append(("quit", self.client_config.timeout))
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
    assert seen == ([("start", 10), ("quit", 300)] if during == "start" else [("start", 10), ("stop", 10), ("quit", 300)])
    assert server.commands("quit") == [("quit",)]
    assert driver.driver is None
    assert finish(True) == []
    assert not list(tmp_path.iterdir())
    assert "appium:record_on_failure" not in server.commands("new_session")[0][1]


class _Screen:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.command_executor = SimpleNamespace(client_config=SimpleNamespace(timeout=300))

    def start_recording_screen(self, **kwargs):
        pass

    def stop_recording_screen(self):
        return self.payloads.pop(0)


def _wrapped(data):
    encoded = base64.b64encode(data).decode()
    return "\r\n".join(encoded[i:i + 4] for i in range(0, len(encoded), 4))


def test_failed_run_keeps_numbered_recordings_and_a_passing_run_discards_them(tmp_path):
    from optics_framework.engines.drivers.appium_failure_recording import AndroidFailureRecording

    kept = AndroidFailureRecording(str(tmp_path / "kept"))
    for data in (b"first", b"second"):
        kept.start(_Screen([_wrapped(data)]))
        kept.stop()
    paths = kept.finish(True)
    assert [(p.name, p.read_bytes()) for p in paths] == [("recording-1.mp4", b"first"), ("recording-2.mp4", b"second")]

    discarded = AndroidFailureRecording(str(tmp_path / "gone"))
    discarded.start(_Screen([_wrapped(b"video")]))
    assert discarded.finish(False) == []
    assert not any((tmp_path / "gone").glob("*")) if (tmp_path / "gone").exists() else True


def test_non_boolean_record_on_failure_is_a_configuration_error(monkeypatch):
    server = AppiumServer()
    capabilities = {"platformName": "Android", "appium:automationName": "UiAutomator2", "record_on_failure": "yes"}
    with pytest.raises(OpticsError) as caught:
        appium_driver(monkeypatch, server, capabilities)
    assert caught.value.code == Code.E0501
