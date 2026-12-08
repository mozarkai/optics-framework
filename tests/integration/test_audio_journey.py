"""A project listens to its device through the airhand board: the ble driver and the audio source on airhand's own fake board."""
import sys
import threading
import time
import wave
import xml.etree.ElementTree as ET

import numpy as np
import pytest

airhand = pytest.importorskip("airhand")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty")

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402

from optics_framework.helper.execute import run_project  # noqa: E402

RATE = 16000
TAP = ("tap", "0.5000", "0.5000")


def chime() -> np.ndarray:
    t = np.arange(int(0.4 * RATE)) / RATE
    notes = [0.4 * np.sin(2 * np.pi * hz * t) * np.exp(-5 * t) for hz in (880, 660)]
    return (np.concatenate(notes) * 32767).astype("<i2")


def noise(seconds: float) -> np.ndarray:
    return (np.random.default_rng(7).standard_normal(int(seconds * RATE)) * 3000).astype("<i2")


def project(folder, port) -> str:
    (folder / "test_cases").mkdir()
    (folder / "modules").mkdir()
    (folder / "config.yaml").write_text(
        "driver_sources:\n"
        "  - ble:\n"
        "      enabled: true\n"
        f"      capabilities: {{port: '{port}', platform: ios, brightness: null, frame: {{width: 1080, height: 2340}}}}\n"
        "elements_sources: []\n"
        "audio_sources:\n"
        "  - airhand: {enabled: true}\n"
        "json_log: false\n"
    )
    with wave.open(str(folder / "chime.wav"), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes(chime().tobytes())
    (folder / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nHear the device,Listen\n")
    (folder / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3\n"
        "Listen,Press By Percentage,50,50,\n"
        "Listen,Assert Sound,chime.wav,0.6,3\n"
        "Listen,Assert Silence,0.5,3,\n"
    )
    return str(folder)


def play(fake: FakeDongle, samples: np.ndarray) -> None:
    for at in range(0, len(samples), 256):
        fake.inject_audio(samples[at:at + 256].tobytes(), sample_rate=RATE, source="hfp")
        time.sleep(256 / RATE)


def chime_then_silence(fake: FakeDongle) -> None:
    play(fake, chime())


def nothing(fake: FakeDongle) -> None:
    """The link stays up and the phone plays nothing."""


def chime_then_noise(fake: FakeDongle) -> None:
    play(fake, np.concatenate([chime(), noise(6)]))


def chime_then_no_link(fake: FakeDongle) -> None:
    play(fake, chime())
    fake.say_event("a2dp=idle")
    fake.say_event("hfp=idle")


@pytest.mark.parametrize("phone, failed_step, code", [
    (chime_then_silence, None, None),
    (nothing, "Assert Sound", "E0207"),
    (chime_then_noise, "Assert Silence", "E0207"),
    (chime_then_no_link, "Assert Silence", "E0109"),
])
def test_a_suite_hears_what_the_device_plays_after_its_last_action(monkeypatch, tmp_path, phone, failed_step, code):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    fake = FakeDongle(hfp_state="audio")

    def device() -> None:
        while TAP not in fake.commands and fake.plugged:
            time.sleep(0.02)
        phone(fake)

    threading.Thread(target=device, daemon=True).start()
    try:
        passed = run_project(project(tmp_path, fake.port), use_printer=False)
    finally:
        fake.unplug()

    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")
    failures = {kw.get("name"): kw.get("code") for kw in report.iter("kw") if kw.get("code") and kw.get("name") != "Listen"}
    assert (passed, failures) == (failed_step is None, {failed_step: code} if failed_step else {})
