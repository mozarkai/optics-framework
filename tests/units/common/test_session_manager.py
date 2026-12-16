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


def _captured_on(tmp_path, steps, modules, **caps):
    """capture_responses on each Android phone of ``steps`` once a session starts that runs a module on each."""
    config = Config(execution_output_path=str(tmp_path), devices={
        name: {"driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android", "udid": name, **caps}}}]}
        for name in steps
    })
    modules = ModuleData(modules=modules)
    cases = {"Shop": [DeviceStep(step, device) for device, step in steps.items()]}
    manager = SessionManager()
    session_id = manager.create_session(
        config, build_linked_list(cases, modules), modules, None, None, open_devices=False, devices=list(steps))
    try:
        return {name: device.config.driver_sources[0]["appium"].capabilities.get("capture_responses")
                for name, device in manager.get_session(session_id).devices.items()}
    finally:
        manager.terminate_session(session_id)


CHECKOUT = [("Press Element", ["Pay"]), ("Wait For Response", ["/api/orders"])]
BROWSE = [("Press Element", ["Home"])]


@pytest.mark.parametrize(("step", "captured"), [
    (("Condition", ["${paid} == 0", "Checkout"]), True),
    (("Condition", ["${paid} == 1", "Browse", "Checkout"]), True),
    (("Condition", ["!Checkout", "Browse"]), True),
    (("Run Loop", ["Checkout", "2"]), True),
    (("Execute Module", ["Checkout"]), True),
    (("Execute Module", ["module_name=Checkout"]), True),
    (("Execute Module", ["module_name=Browse", "module_name=Checkout"]), True),
    (("Condition", ["  !Checkout ", "Browse"]), True),
    (("Condition", ["${paid} == 0", "  Checkout "]), True),
    (("Condition", ["\t!Checkout\t", "Browse"]), True),
    (("Condition", ["${paid} == 0", "\tCheckout"]), None),
    (("Condition", ["${paid} == 0", "Browse"]), None),
], ids=["a Condition target", "a Condition's else target", "a module a Condition runs as its condition",
        "a Run Loop target", "an Execute Module module", "an Execute Module module named as module_name=",
        "the last module_name= of an Execute Module, as the runner binds it", "a Condition's module condition with spaces around it",
        "a Condition target with spaces around it", "a Condition's module condition with tabs around it",
        "a Condition target after a tab, which the runner does not run",
        "a Condition whose modules wait for none"])
def test_a_module_that_a_flow_control_step_runs_waits_for_what_that_module_waits_for(tmp_path, step, captured):
    modules = {"Checkout": CHECKOUT, "Browse": BROWSE, "Order": [("Launch App", []), step]}
    assert _captured_on(tmp_path, {"PH1": "Order"}, modules) == {"PH1": captured}


def test_a_module_that_runs_one_which_runs_it_again_waits_for_what_either_waits_for(tmp_path):
    # Checkout retries through Retry Payment, which runs Checkout again: each waits for the response Checkout waits for.
    modules = {
        "Checkout": [("Press Element", ["Pay"]), ("Condition", ["!Paid", "Retry Payment"]), ("Wait For Response", ["/api/orders"])],
        "Retry Payment": [("Press Element", ["Retry"]), ("Checkout", [])],
        "Paid": [("Assert Presence", ["Thank you"])],
    }
    assert _captured_on(tmp_path, {"PH1": "Checkout", "PH2": "Retry Payment"}, modules) == {"PH1": True, "PH2": True}


@pytest.mark.parametrize(("caps", "captured"), [
    ({"appium:chromeLoggingPrefs": {"performance": "OFF"}}, None),
    ({"chromeLoggingPrefs": {"performance": "INFO"}}, None),
    ({"appium:options": {"chromeLoggingPrefs": {"performance": "OFF"}}}, None),
    ({"appium:chromeLoggingPrefs": {"performance": "ALL"}}, True),
    ({"appium:chromeLoggingPrefs": {"browser": "OFF"}}, True),
], ids=["appium:chromeLoggingPrefs", "chromeLoggingPrefs", "chromeLoggingPrefs in appium:options",
        "the level capture sets", "another log's level"])
def test_a_suite_leaves_capture_off_where_the_config_sets_the_performance_log_level_capture_would_change(tmp_path, caps, captured):
    # Capture reads the ChromeDriver performance log at ALL: only a capture_responses: true of the config overrides a level it sets.
    assert _captured_on(tmp_path, {"PH1": "Checkout"}, {"Checkout": CHECKOUT}, **caps) == {"PH1": captured}
