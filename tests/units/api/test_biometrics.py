from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.api.app_management import AppManagement
from optics_framework.common import agent_core
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics


class _DummyDriver(DriverInterface):
    """Minimal concrete driver that inherits default optional capabilities."""

    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        return None

    def launch_other_app(self, app_name, event_name):
        pass

    def get_app_version(self):
        return "1.0"

    def press_coordinates(self, coor_x, coor_y, event_name=None):
        pass

    def press_element(self, element, repeat, event_name=None):
        pass

    def press_percentage_coordinates(self, percentage_x, percentage_y, repeat, event_name=None):
        pass

    def enter_text(self, text, event_name=None):
        pass

    def enter_text_element(self, element, text, event_name=None):
        pass

    def enter_text_using_keyboard(self, text, event_name=None):
        pass

    def press_keycode(self, keycode, event_name=None):
        pass

    def clear_text(self, event_name=None):
        pass

    def clear_text_element(self, element, event_name=None):
        pass

    def swipe(self, x_coor, y_coor, direction, swipe_length, event_name=None):
        pass

    def swipe_percentage(self, x_percentage, y_percentage, direction, swipe_percentage, event_name=None):
        pass

    def swipe_element(self, element, direction, swipe_length, event_name=None):
        pass

    def scroll(self, direction, duration, event_name=None):
        pass

    def get_text_element(self, element):
        return ""

    def terminate(self, event_name=None):
        pass

    def force_terminate_app(self, app_name, event_name=None):
        pass

    def get_driver_session_id(self):
        return None

    def execute_script(self, script, *args, event_name=None):
        return None


def _make_optics(mock_driver: MagicMock) -> Optics:
    mock_driver.instances = []
    builder = SimpleNamespace(
        get_driver=lambda: mock_driver,
        get_element_source=lambda: None,
        get_text_detection=lambda: None,
        get_image_detection=lambda: None,
        session_config=None,
    )
    optics = Optics()
    optics.app_management = AppManagement(builder)  # type: ignore[arg-type]
    return optics


def test_default_driver_does_not_support_biometrics():
    driver = _DummyDriver()
    assert not driver.supports("enroll_biometrics")
    assert not driver.supports("answer_biometric_prompt")

    with pytest.raises(OpticsError) as exc_info:
        driver.enroll_biometrics()
    assert exc_info.value.code == Code.E0105

    with pytest.raises(OpticsError) as exc_info:
        driver.answer_biometric_prompt()
    assert exc_info.value.code == Code.E0105


def test_agent_core_runs_on_hides_biometrics_when_unsupported():
    driver = _DummyDriver()
    assert not agent_core.runs_on(AppManagement.enroll_biometrics, driver.supports)
    assert not agent_core.runs_on(AppManagement.answer_biometric_prompt, driver.supports)

    assert agent_core.runs_on(AppManagement.enroll_biometrics, lambda cap: cap == "enroll_biometrics")
    assert agent_core.runs_on(AppManagement.answer_biometric_prompt, lambda cap: cap == "answer_biometric_prompt")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("True", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
    ],
)
def test_optics_enroll_biometrics_parsing(raw, expected):
    driver = MagicMock()
    optics = _make_optics(driver)
    optics.enroll_biometrics(enrolled=raw, event_name="ev")
    driver.enroll_biometrics.assert_called_once_with(enrolled=expected, event_name="ev")


def test_optics_enroll_biometrics_invalid_value():
    optics = _make_optics(MagicMock())
    with pytest.raises(OpticsError) as exc_info:
        optics.enroll_biometrics(enrolled="maybe")
    assert exc_info.value.code == Code.E0403


@pytest.mark.parametrize(
    ("result", "kind", "expected_match", "expected_kind"),
    [
        ("match", "face", True, "face"),
        ("MATCH", "faceId", True, "face"),
        ("no_match", "touch", False, "touch"),
        ("no_match", "touchId", False, "touch"),
        ("match", "fingerprint", True, "touch"),
    ],
)
def test_optics_answer_biometric_prompt_parsing(result, kind, expected_match, expected_kind):
    driver = MagicMock()
    optics = _make_optics(driver)
    optics.answer_biometric_prompt(result=result, kind=kind, event_name="bio_ev")
    driver.answer_biometric_prompt.assert_called_once_with(
        match=expected_match, kind=expected_kind, event_name="bio_ev"
    )


def test_optics_answer_biometric_prompt_invalid_args():
    optics = _make_optics(MagicMock())
    with pytest.raises(OpticsError) as exc_info:
        optics.answer_biometric_prompt(result="accept")
    assert exc_info.value.code == Code.E0403

    with pytest.raises(OpticsError) as exc_info:
        optics.answer_biometric_prompt(result="match", kind="iris")
    assert exc_info.value.code == Code.E0403


def _make_fake_appium(platform: str, execute_script_mock: MagicMock):
    from optics_framework.engines.drivers.appium import Appium

    app = object.__new__(Appium)
    app.PLATFORM_ANDROID = "android"
    app.PLATFORM_IOS = "ios"
    app._active_platform = lambda: platform
    app._require_driver = lambda: SimpleNamespace(execute_script=execute_script_mock)
    app.event_sdk = MagicMock()
    return app


def test_appium_ios_enroll_and_answer_biometrics():
    exec_mock = MagicMock()
    app = _make_fake_appium("ios", exec_mock)

    app.enroll_biometrics(enrolled=True, event_name="enroll_ev")
    exec_mock.assert_called_with("mobile: enrollBiometric", {"isEnabled": True})
    app.event_sdk.capture_event.assert_called_with("enroll_ev")

    app.answer_biometric_prompt(match=True, kind="face")
    exec_mock.assert_called_with("mobile: sendBiometricMatch", {"type": "faceId", "match": True})

    app.answer_biometric_prompt(match=False, kind="touch")
    exec_mock.assert_called_with("mobile: sendBiometricMatch", {"type": "touchId", "match": False})


def test_appium_android_enroll_refused_with_hint_and_answer_fingerprint():
    exec_mock = MagicMock()
    app = _make_fake_appium("android", exec_mock)

    assert not app.supports("enroll_biometrics")
    assert app.supports("answer_biometric_prompt")

    with pytest.raises(OpticsError) as exc_info:
        app.enroll_biometrics(enrolled=True)
    assert exc_info.value.code == Code.E0105
    assert "emulator" in str(exc_info.value).lower()

    app.answer_biometric_prompt(match=True, kind="face")
    exec_mock.assert_called_with("mobile: fingerprint", {"fingerprintId": 1})

    app.answer_biometric_prompt(match=False, kind="face")
    exec_mock.assert_called_with("mobile: fingerprint", {"fingerprintId": 99})


def test_appium_real_device_refusal_maps_to_e0105():
    exec_mock = MagicMock(side_effect=RuntimeError("Fingerprint method is only available for emulators"))
    app = _make_fake_appium("android", exec_mock)

    with pytest.raises(OpticsError) as exc_info:
        app.answer_biometric_prompt(match=True)
    assert exc_info.value.code == Code.E0105
    assert "emulators and simulators only" in str(exc_info.value).lower()


def test_appium_unexpected_error_maps_to_e0401():
    cause = RuntimeError("socket hang up")
    exec_mock = MagicMock(side_effect=cause)
    app = _make_fake_appium("ios", exec_mock)

    with pytest.raises(OpticsError) as exc_info:
        app.answer_biometric_prompt(match=True)
    assert exc_info.value.code == Code.E0401
    assert exc_info.value.message == "Biometric command 'mobile: sendBiometricMatch' failed"
    assert exc_info.value.__cause__ is cause


def test_appium_dead_session_maps_to_e0106():
    exec_mock = MagicMock(side_effect=InvalidSessionIdException("session is terminated"))
    app = _make_fake_appium("ios", exec_mock)

    with pytest.raises(OpticsError) as exc_info:
        app.answer_biometric_prompt(match=True)
    assert exc_info.value.code == Code.E0106
