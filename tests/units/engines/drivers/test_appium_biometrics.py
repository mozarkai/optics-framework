"""Biometric enroll / answer on Appium iOS simulators and Android emulators."""

import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "in.app",
    "appium:appActivity": ".Main",
}
IOS = {
    "platformName": "iOS",
    "appium:automationName": "XCUITest",
    "appium:bundleId": "in.app",
}
MAC = {
    "platformName": "Mac",
    "appium:automationName": "Mac2",
    "appium:bundleId": "com.apple.TextEdit",
    "appium:appName": "TextEdit",
}


def test_ios_enrolls_biometrics_and_answers_a_face_match(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, IOS)

    driver.enroll_biometric(True)
    driver.answer_biometric(True, kind="face")

    assert server.commands("mobile: enrollBiometric") == [
        ("mobile: enrollBiometric", {"isEnabled": True})
    ]
    assert server.commands("mobile: sendBiometricMatch") == [
        ("mobile: sendBiometricMatch", {"type": "faceId", "match": True})
    ]


def test_ios_answers_a_touch_no_match_by_default_kind(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, IOS)

    driver.answer_biometric(False)

    assert server.commands("mobile: sendBiometricMatch") == [
        ("mobile: sendBiometricMatch", {"type": "touchId", "match": False})
    ]


def test_android_answers_with_enrolled_and_unknown_fingerprint_ids(monkeypatch):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.answer_biometric(True)
    driver.answer_biometric(False)

    assert server.commands("mobile: fingerprint") == [
        ("mobile: fingerprint", {"fingerprintId": 1}),
        ("mobile: fingerprint", {"fingerprintId": 999}),
    ]


def test_android_refuses_enroll_biometrics(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), ANDROID)

    with pytest.raises(OpticsError) as refused:
        driver.enroll_biometric(True)

    assert refused.value.code == Code.E0105
    assert not driver.supports("enroll_biometric")
    assert driver.supports("answer_biometric")


def test_android_refuses_kind_on_answer(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), ANDROID)

    with pytest.raises(OpticsError) as refused:
        driver.answer_biometric(True, kind="face")

    assert refused.value.code == Code.E0403
    assert "iOS only" in str(refused.value)


def test_desktop_refuses_biometric_keywords(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), MAC)

    with pytest.raises(OpticsError) as enroll:
        driver.enroll_biometric(True)
    with pytest.raises(OpticsError) as answer:
        driver.answer_biometric(True)

    assert enroll.value.code == Code.E0105
    assert answer.value.code == Code.E0105
    assert not driver.supports("enroll_biometric")
    assert not driver.supports("answer_biometric")


def test_real_device_refusal_becomes_e0105(monkeypatch):
    # xcuitest wording on a physical device (enrollBiometric).
    server = AppiumServer(
        {
            "mobile: enrollBiometric": WebDriverException(
                "Biometric enrollment can only be performed on Simulator"
            )
        }
    )
    driver = started_driver(monkeypatch, server, IOS)

    with pytest.raises(OpticsError) as failed:
        driver.enroll_biometric(True)

    assert failed.value.code == Code.E0105
    assert "emulators and simulators only" in str(failed.value)


def test_other_driver_errors_become_e0401(monkeypatch):
    server = AppiumServer({"mobile: fingerprint": WebDriverException("fingerprint service busy")})
    driver = started_driver(monkeypatch, server, ANDROID)

    with pytest.raises(OpticsError) as failed:
        driver.answer_biometric(True)

    assert failed.value.code == Code.E0401
    assert "Could not answer the biometric prompt" in str(failed.value)
