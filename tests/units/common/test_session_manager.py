import tempfile
import weakref
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import DeviceStep, ModuleData
from optics_framework.common.session_manager import SessionManager
from optics_framework.helper.execute import build_linked_list


def test_a_session_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    output = str(tmp_path / "output")
    manager = SessionManager()
    config = Config(driver_sources=[{"nodriver": {"enabled": True}}], execution_output_path=output)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)
    assert caught.value.code == Code.E0601
    assert list((tmp_path / "temp").iterdir()) == []

    # dry_run (open_devices=False) also refuses an unknown driver name with E0601.
    with pytest.raises(OpticsError) as dry_caught:
        manager.create_session(config, None, None, None, None, open_devices=False)
    assert dry_caught.value.code == Code.E0601

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


def test_a_terminated_session_frees_its_engines_while_a_caller_still_holds_them(tmp_path):
    manager = SessionManager()
    config = Config(image_detection=[{"templatematch": {"enabled": True}}], execution_output_path=str(tmp_path))
    session_id = manager.create_session(config, None, None, None, None)
    held = manager.get_session(session_id).optics.get_image_detection()
    engine = weakref.ref(held.instances[0])

    manager.terminate_session(session_id)

    assert engine() is None


@pytest.mark.parametrize("driver_fails", [False, True])
def test_terminating_session_delivers_pending_events_once(monkeypatch, driver_fails):
    manager = SessionManager()
    session_id = manager.create_session(Config(), None, None, None, None)
    session = manager.get_session(session_id)
    assert session is not None

    def terminate_driver():
        session.event_sdk.all_events.append({"eventName": "Driver closed"})
        if driver_fails:
            raise RuntimeError("driver lost its connection")

    session.driver = SimpleNamespace(terminate=terminate_driver)
    delivered = []

    def send_batch(events):
        delivered.extend(events)
        return True

    monkeypatch.setattr(session.event_sdk, "send_batch_events", send_batch)
    session.event_sdk.all_events.append({"eventName": "Step completed"})

    manager.terminate_session(session_id)
    manager.terminate_session(session_id)

    assert delivered == [{"eventName": "Step completed"}, {"eventName": "Driver closed"}]
    assert manager.get_session(session_id) is None


def test_a_suite_turns_capture_responses_on_only_where_its_steps_wait_for_a_response(tmp_path):
    def appium(platform, **caps):
        return [{"appium": {"enabled": True, "capabilities": {"platformName": platform, **caps}}}]

    def selenium(**caps):
        return [{"selenium": {"enabled": True, "capabilities": {"browserName": "chrome", **caps}}}]

    config = Config(execution_output_path=str(tmp_path), devices={
        "phone": {"driver_sources": appium("Android", udid="PH1")},
        "tv": {"driver_sources": appium("Android", udid="TV1")},
        "iphone": {"driver_sources": appium("iOS", udid="IP1")},
        "web": {"driver_sources": selenium()},
        "kiosk": {"driver_sources": selenium(capture_responses=False)},
    })
    modules = ModuleData(modules={
        "Checkout": [("Press Element", ["Pay"]), ("Wait For Response", ["/api/orders"])],
        # A module that runs another waits for what that one waits for.
        "Order": [("Launch App", []), ("Checkout", [])],
        "Browse": [("Press Element", ["Home"])],
    })
    steps = {"phone": "Order", "tv": "Browse", "iphone": "Checkout", "web": "Checkout", "kiosk": "Checkout"}
    cases = {"Shop": [DeviceStep(step, device) for device, step in steps.items()]}

    manager = SessionManager()
    session_id = manager.create_session(
        config, build_linked_list(cases, modules), modules, None, None, open_devices=False, devices=list(steps))
    try:
        devices = manager.get_session(session_id).devices
        captured = {name: next(iter(device.config.driver_sources[0].values())).capabilities.get("capture_responses")
                    for name, device in devices.items()}
    finally:
        manager.terminate_session(session_id)

    # Appium reads responses on Android alone, and a capture_responses of the config stays as it is.
    assert captured == {"phone": True, "tv": None, "iphone": None, "web": True, "kiosk": False}
    assert "capture_responses" not in config.devices["phone"].driver_sources[0]["appium"].capabilities
