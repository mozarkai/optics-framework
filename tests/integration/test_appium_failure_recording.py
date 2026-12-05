"""Exercise Appium run artifact retention on an Android emulator."""
import json
import os
import urllib.request

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box


@pytest.fixture(scope="module")
def emulator():
    serial = os.environ.get("OPTICS_E2E_EMULATOR")
    if not serial:
        pytest.skip("Set OPTICS_E2E_EMULATOR to an Android emulator serial")
    url = os.environ.get("OPTICS_E2E_APPIUM_URL", "http://127.0.0.1:4723")
    try:
        with urllib.request.urlopen(f"{url}/status", timeout=3):  # nosec B310
            pass
    except OSError as exc:
        pytest.skip(f"No Appium server at {url}: {exc}")
    return serial, url


@pytest.mark.parametrize(("enabled", "passes", "teardown"), [
    (False, False, True),
    (True, True, True),
    (True, False, True),
    (True, False, False),
], ids=["default-off", "pass", "fail-with-teardown", "fail-with-open-session"])
def test_android_recording_is_retained_only_on_failure(tmp_path, emulator, enabled, passes, teardown):
    serial, url = emulator
    capabilities = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "udid": serial,
        "appPackage": "com.android.settings",
        "appActivity": ".Settings",
    }
    if enabled:
        capabilities["record_on_failure"] = True
    config = {
        "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": capabilities}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    }
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\nSuite Setup,Launch\nRecording,Journey\n"
        + ("Suite Teardown,Close\n" if teardown else ""),
        encoding="utf-8",
    )
    assertion = "Journey,Assert Equality,1,1" if passes else "Journey,Assert Equality,1,2"
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "Launch,Launch App,,\nJourney,Sleep,2,\n"
        f"{assertion}\nClose,Close And Terminate App,,\n",
        encoding="utf-8",
    )
    assert run_project(str(tmp_path), use_printer=False) is passes

    recordings = list((tmp_path / "out").glob("appium-recordings-*"))
    if enabled and not passes:
        (directory,) = recordings
        (recording,) = directory.iterdir()
        assert recording.suffix == ".mp4"
        video = recording.read_bytes()
        assert video[4:8] == b"ftyp"
        assert b"moov" in video
        assert b"mdat" in video
    else:
        assert not recordings
