"""Get Logs on an Android emulator: the app's crash comes back through Appium, and another process's lines do not."""
import os
import shutil
import subprocess  # nosec
import time
import urllib.request
import uuid

import pytest

from optics_framework.optics import Optics

pytestmark = pytest.mark.black_box

APPIUM_URL = os.environ.get("OPTICS_E2E_APPIUM_URL", "http://127.0.0.1:4723")


def _adb(serial, *args):
    return subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, check=True).stdout  # nosec


@pytest.fixture(scope="module")
def emulator():
    serial = os.environ.get("OPTICS_E2E_EMULATOR")
    if not serial:
        pytest.skip("Set OPTICS_E2E_EMULATOR to a booted emulator's serial, such as emulator-5554")
    try:
        urllib.request.urlopen(f"{APPIUM_URL}/status", timeout=3)  # nosec
    except OSError as e:
        pytest.skip(f"No Appium server at {APPIUM_URL}: {e}")
    if shutil.which("adb") is None:
        pytest.skip("adb is not on PATH")
    return serial


def _crash(optics, deadline_s=15.0):
    """The app's error lines, once Appium's logcat capture has caught up with its crash."""
    deadline = time.monotonic() + deadline_s
    while True:
        found = optics.get_logs(level="error", contains="AndroidRuntime")
        if found or time.monotonic() > deadline:
            return found
        time.sleep(0.5)


def test_get_logs_returns_the_apps_crash_and_not_other_processes_lines(tmp_path, emulator):
    tag = f"OpticsJourney{uuid.uuid4().hex[:8]}"
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": APPIUM_URL, "capabilities": {
            "platformName": "Android", "automationName": "UiAutomator2", "udid": emulator,
            "appPackage": "com.android.settings", "appActivity": ".Settings",
        }}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    try:
        optics.launch_app()
        optics.get_logs(since_last_call="true")
        _adb(emulator, "shell", "log", "-p", "e", "-t", tag, "another process failed")
        _adb(emulator, "shell", "am", "crash", "com.android.settings")
        crash = _crash(optics)
        since = optics.get_logs(level="error", since_last_call="true")
        again = optics.get_logs(level="error", since_last_call="true")
    finally:
        optics.quit()

    assert {(r["source"], r["level"]) for r in crash} == {("logcat", "error")}
    assert crash[0]["message"].endswith("AndroidRuntime: FATAL EXCEPTION: main")
    assert crash[1]["message"].endswith("AndroidRuntime: Process: com.android.settings, PID: " + crash[0]["message"].split()[2])
    assert any("AndroidRuntime: FATAL EXCEPTION: main" in r["message"] for r in since)
    assert not any(tag in r["message"] for r in since)
    assert again == []
