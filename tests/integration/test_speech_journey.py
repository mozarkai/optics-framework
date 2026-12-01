"""Speech checks in a web suite: the session listens through an audio input while the browser runs the steps."""

import asyncio
import importlib.util
import os
import pathlib
import shutil
import subprocess  # nosec B404
import wave
import xml.etree.ElementTree as ET  # nosec B405
from types import SimpleNamespace

import numpy as np
import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.engines.audio_sources import audio_input  # noqa: E402
from optics_framework.engines.speech_models import faster_whisper as whisper_engine  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from tests.units.fakes import SoundCard  # noqa: E402

pytestmark = pytest.mark.black_box

STORE_URL = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
audio_sources:
  - audio_input:
      enabled: true
      capabilities:
        device: loopback
speech_to_text:
  - faster_whisper:
      enabled: true
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Store
Hear the payment,Payment Spoken
A phrase said once passes one check,Payment Spoken Again
Suite Teardown,Close Store
"""

MODULES = f"""\
module_name,module_step,param_1,param_2
Open Store,Launch App,{STORE_URL}
Payment Spoken,Assert Spoken Text,"Payment, done!",5
Payment Spoken,Assert Spoken Text,thank you,5
Payment Spoken Again,Assert Spoken Text,payment done,3
Close Store,Close And Terminate App
"""

PITCHES = {"payment": 440.0, "done": 660.0, "thank": 880.0, "you": 1100.0, "goodbye": 1320.0}


def _tones(rate):
    """The line as a burst of its own pitch for each word, 0.3 s long and 0.1 s apart."""
    recording = np.zeros(int(rate * 3.0), np.float32)
    burst = np.arange(int(0.3 * rate)) / rate
    for n, pitch in enumerate(PITCHES.values()):
        at = int((0.2 + 0.4 * n) * rate)
        recording[at:at + len(burst)] = 0.5 * np.sin(2 * np.pi * pitch * burst)
    return recording


class ToneWhisper:
    """``faster_whisper.WhisperModel`` that hears each burst of one pitch as the word the pitch stands for."""

    def __init__(self, *_args, **_kwargs):
        pass

    def transcribe(self, audio, **_options):
        frames = audio[: len(audio) // 160 * 160].reshape(-1, 160)
        loud = [*(np.sqrt((frames ** 2).mean(axis=1)) > 0.1), False]
        words, start = [], None
        for i, on in enumerate(loud):
            if on and start is None:
                start = i
            elif not on and start is not None:
                if i - start >= 5:
                    burst = audio[start * 160:i * 160]
                    pitch = np.fft.rfftfreq(len(burst), 1 / 16000)[np.abs(np.fft.rfft(burst)).argmax()]
                    word = min(PITCHES, key=lambda name: abs(PITCHES[name] - pitch))
                    words.append(SimpleNamespace(word=f" {word}", start=start / 100, end=i / 100))
                start = None
        return iter([SimpleNamespace(words=words)]), SimpleNamespace(language="en")


def _spoken(tmp_path):
    """The line as this Mac says it, for the real engine."""
    path = tmp_path / "said.wav"
    subprocess.run(  # nosec B603 B607
        ["say", "-o", str(path), "--data-format=LEI16@22050", "Payment done. Thank you. Goodbye."], check=True,
    )
    with wave.open(str(path)) as said:
        samples = np.frombuffer(said.readframes(said.getnframes()), "<i2").astype(np.float32) / 32768
    return np.concatenate([np.zeros(int(0.3 * 22050), np.float32), samples]), 22050


def _whisper_ready():
    if shutil.which("say") is None or importlib.util.find_spec("faster_whisper") is None:
        return False
    from faster_whisper.utils import download_model
    try:
        download_model("base", local_files_only=True)
    except Exception:  # noqa: BLE001 - any failure means the model is not on this computer
        return False
    return True


@pytest.fixture(params=[
    "tones",
    pytest.param("whisper", marks=pytest.mark.skipif(not _whisper_ready(), reason="needs macOS say and faster-whisper's base model")),
])
def sound_card(request, tmp_path, monkeypatch):
    if request.param == "tones":
        card = SoundCard(_tones(48000), 48000, drops_at=3.5)
        monkeypatch.setattr(whisper_engine, "WhisperModel", ToneWhisper)
    else:
        card = SoundCard(*_spoken(tmp_path), drops_at=3.5)
    monkeypatch.setattr(audio_input, "sd", card)
    return card


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


def _project(folder, config=CONFIG):
    files = {
        "config.yaml": config,
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": MODULES,
        "test_data/elements.csv": "Element_Name,Element_ID\n",
    }
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(folder)


def _results(folder):
    report = ET.parse(folder / "execution_output" / "junit_output.xml")  # nosec B314
    return {case.get("name"): case.find("failure") for case in report.iter("testcase")}


def test_each_check_hears_what_was_said_after_the_words_the_last_check_matched(tmp_path, sound_card):
    assert run_project(_project(tmp_path / "suite"), use_printer=False) is False

    failures = _results(tmp_path / "suite")
    assert failures["Hear the payment"] is None
    message = failures["A phrase said once passes one check"].get("message")
    assert "did not say 'payment done' within 3 seconds: it said 'goodbye'" in message.lower()
    recordings = sorted((tmp_path / "suite" / "execution_output").glob("*-assert_spoken_text.wav"))
    assert len(recordings) == 3
    assert recordings[-1].name in message
    assert "The input lost sound once while listening, so words may be missing." in message
    with wave.open(str(recordings[-1])) as heard:
        assert heard.getnframes() / heard.getframerate() >= 2.5
    assert [stream.closed for stream in sound_card.streams] == [True]


def test_a_check_without_an_audio_source_names_the_setting(tmp_path):
    config = CONFIG.split("audio_sources:")[0]
    assert run_project(_project(tmp_path / "suite", config), use_printer=False) is False

    message = _results(tmp_path / "suite")["Hear the payment"].get("message")
    assert "No audio source: enable an entry under audio_sources in config.yaml." in message
