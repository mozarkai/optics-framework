"""Biometric prompts in a project run on an Appium session: the commands each step sends and the code a refusal fails with."""
import xml.etree.ElementTree as ET  # nosec B405 - parses the run's own report

import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import WebDriverException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from optics_framework.helper.execute import run_project
from tests.units.fake_appium import AppiumServer

pytestmark = pytest.mark.white_box

ANDROID = "{platformName: Android, 'appium:automationName': UiAutomator2}"
IOS = "{platformName: iOS, 'appium:automationName': XCUITest}"
BIOMETRIC = ("mobile: enrollBiometric", "mobile: sendBiometricMatch", "mobile: fingerprint")


def run(monkeypatch, tmp_path, server, capabilities, steps):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n"
        "  - appium:\n"
        "      enabled: true\n"
        "      url: http://appium.test:4723\n"
        f"      capabilities: {capabilities}\n"
        "elements_sources: []\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Biometric login\n")
    rows = "".join(f"Biometric login,{step}\n" for step in ["Start Appium Session", *steps])
    (tmp_path / "modules" / "modules.csv").write_text(f"module_name,module_step,param_1,param_2\n{rows}")
    passed = run_project(str(tmp_path), use_printer=False)
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()  # nosec B314
    case = report.find(".//testcase[@name='Sign in']")
    failure = case.find("failure") if case.find("failure") is not None else case.find("error")
    return passed, None if failure is None else failure.get("code")


@pytest.mark.parametrize("capabilities, steps, sent", [
    pytest.param(IOS, ["Enroll Biometrics", "Answer Biometric Prompt", "Answer Biometric Prompt,no_match,fingerprint",
                       "Enroll Biometrics,false"], [
        ("mobile: enrollBiometric", {"isEnabled": True}),
        ("mobile: sendBiometricMatch", {"type": "faceId", "match": True}),
        ("mobile: sendBiometricMatch", {"type": "touchId", "match": False}),
        ("mobile: enrollBiometric", {"isEnabled": False}),
    ], id="ios simulator"),
    pytest.param(ANDROID, ["Answer Biometric Prompt,match", "Answer Biometric Prompt,no match,fingerprint"], [
        ("mobile: fingerprint", {"fingerprintId": 1}),
        ("mobile: fingerprint", {"fingerprintId": 10}),
    ], id="android emulator"),
])
def test_a_suite_passes_and_fails_the_biometric_prompt(monkeypatch, tmp_path, capabilities, steps, sent):
    server = AppiumServer()
    assert run(monkeypatch, tmp_path, server, capabilities, steps) == (True, None)
    assert server.commands(*BIOMETRIC) == sent


REAL_ANDROID = WebDriverException("An unknown server-side error occurred: fingerprint is only available for emulators")
REAL_IPHONE = WebDriverException("An unknown server-side error occurred: Sending biometric match can only be performed on Simulator")
SERVER_STOPPED = MaxRetryError(None, "/session/s1/execute/sync", NewConnectionError(None, "Connection refused"))


@pytest.mark.parametrize("capabilities, answers, step, code", [
    pytest.param(ANDROID, {"mobile: fingerprint": REAL_ANDROID}, "Answer Biometric Prompt", "E0105", id="real android device"),
    pytest.param(IOS, {"mobile: sendBiometricMatch": REAL_IPHONE}, "Answer Biometric Prompt", "E0105", id="real iphone"),
    pytest.param(IOS, {"mobile: sendBiometricMatch": WebDriverException("WDA crashed")}, "Answer Biometric Prompt",
                 "E0401", id="a simulator that fails for another reason"),
    pytest.param(ANDROID, {}, "Enroll Biometrics", "E0105", id="enrolling an android emulator"),
    pytest.param(ANDROID, {}, "Answer Biometric Prompt,match,face", "E0105", id="a face on an android emulator"),
    pytest.param(IOS, {"mobile: sendBiometricMatch": SERVER_STOPPED}, "Answer Biometric Prompt", "E0106",
                 id="an appium server that stopped"),
    pytest.param(IOS, {}, "Answer Biometric Prompt,maybe", "E0403", id="an unknown result"),
    pytest.param(IOS, {}, "Enroll Biometrics,tru", "E0403", id="a mistyped enrolled flag"),
])
def test_a_prompt_the_device_cannot_answer_fails_the_step_with_its_reason(monkeypatch, tmp_path, capabilities, answers, step, code):
    server = AppiumServer(answers)
    assert run(monkeypatch, tmp_path, server, capabilities, [step]) == (False, code)


def test_a_service_caller_answers_the_prompt_naming_only_the_params_it_needs(monkeypatch):
    from fastapi.testclient import TestClient

    from optics_framework.common import expose_api

    server = AppiumServer()
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "iOS", "automationName": "XCUITest"}}
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}], "elements_sources": []})
        session_id = started.json()["session_id"]
        try:
            # kind sits between the two named params, so the server has to fill it with its real default.
            answered = client.post(f"/v1/sessions/{session_id}/action", json={
                "mode": "keyword", "keyword": "answer_biometric_prompt", "params": {"result": "match", "event_name": "signed_in"},
            })
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")
    assert answered.json()["status"] == "SUCCESS", answered.text
    assert server.commands("mobile: sendBiometricMatch") == [("mobile: sendBiometricMatch", {"type": "faceId", "match": True})]
