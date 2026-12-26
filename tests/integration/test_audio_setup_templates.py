"""The audio sample projects run as shipped once the board is the user's: the assistant question and the voice menu call."""
import shutil
import sys
import threading
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import numpy as np
import pytest

airhand = pytest.importorskip("airhand")
pytest.importorskip("faster_whisper")
pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty"),
    pytest.mark.skipif(shutil.which("say") is None, reason="the samples speak with the macOS system voice"),
]

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402

from optics_framework.engines.text_to_speech.system_voice import SystemVoice  # noqa: E402
from optics_framework.helper import initialize  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402

RATE = 16000


def _say(fake: FakeDongle, text: str) -> None:
    samples, rate = SystemVoice().synthesize(text)
    pcm = (np.interp(np.arange(0, len(samples), rate / RATE), np.arange(len(samples)), samples) * 32767).astype("<i2")
    start = time.monotonic()
    for at in range(0, len(pcm), 256):
        fake.inject_audio(pcm[at:at + 256].tobytes(), sample_rate=RATE, source="hfp")
        # A board streams by its own clock: a sleep that runs long must not make the sound late.
        time.sleep(max(0.0, start + (at + 256) / RATE - time.monotonic()))


def _sent(command: tuple[str, ...]):
    return lambda fake: command in fake.commands


def _spoke_to():
    """A check that is true once the suite spoke and then sent nothing for 0.4 s."""
    last = {"size": 0, "at": 0.0}

    def stopped(fake: FakeDongle) -> bool:
        size = len(fake.tx_audio)
        if size != last["size"]:
            last.update(size=size, at=time.monotonic())
        return size > 0 and time.monotonic() - last["at"] >= 0.4
    return stopped


def _answer(fake: FakeDongle, script) -> None:
    for heard, reply in script:
        while not heard(fake):
            if not fake.plugged:
                return
            time.sleep(0.05)
        fake.tx_audio.clear()
        _say(fake, reply)


SAMPLES = {
    "ble_assistant": (
        [(_spoke_to(), "It's Monday, December 14th.")],
        [("call", "assistant", "on")],
    ),
    "ble_voice_menu": (
        [
            (_sent(("call", "dial", "5550100")), "Welcome to the test line."),
            (_sent(("call", "tones", "1")), "Press two for the next menu."),
            (_spoke_to(), "How can I help you today?"),
        ],
        [("call", "dial", "5550100"), ("call", "tones", "1"), ("call", "end")],
    ),
}


@pytest.mark.parametrize("sample", list(SAMPLES))
def test_an_audio_sample_runs_on_the_users_board(monkeypatch, tmp_path, sample):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    script, calls = SAMPLES[sample]
    initialize.create_project(SimpleNamespace(name=sample, path=str(tmp_path), force=False, template=sample, git_init=False),
                              show_next_steps=False, pick_template=False)
    project = tmp_path / sample
    fake = FakeDongle(hfp_state="audio")
    config = project / "config.yaml"
    config.write_text(config.read_text().replace("        platform:", f"        port: '{fake.port}'\n        brightness: null\n        platform:"))
    threading.Thread(target=_answer, args=(fake, script), daemon=True).start()
    try:
        passed = run_project(str(project), use_printer=False)
        sent = [command for command in fake.commands if command[0] == "call"]
    finally:
        fake.unplug()

    report = ET.parse(project / "execution_output" / "junit_output.xml")
    assert ([kw.get("name") for kw in report.iter("kw") if kw.get("code")], sent, passed) == ([], calls, True)
