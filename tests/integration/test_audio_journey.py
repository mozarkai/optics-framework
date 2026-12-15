"""A project listens to its device through the airhand board: the ble driver and the audio source on airhand's own fake board."""
import shutil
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

from optics_framework.common.error import OpticsError  # noqa: E402
from optics_framework.common.speech_match import holds  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402

RATE = 16000
VOICE = "system_voice" if shutil.which("say") else "kokoro"
TAP = ("tap", "0.5000", "0.5000")


def chime() -> np.ndarray:
    t = np.arange(int(0.4 * RATE)) / RATE
    notes = [0.4 * np.sin(2 * np.pi * hz * t) * np.exp(-5 * t) for hz in (880, 660)]
    return (np.concatenate(notes) * 32767).astype("<i2")


def noise(seconds: float) -> np.ndarray:
    return (np.random.default_rng(7).standard_normal(int(seconds * RATE)) * 3000).astype("<i2")


def project(folder, port, steps) -> str:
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
        "speech_to_text:\n"
        "  - faster_whisper: {enabled: true, capabilities: {language: en}}\n"
        "text_to_speech:\n"
        f"  - {VOICE}: {{enabled: true}}\n"
        "json_log: false\n"
    )
    with wave.open(str(folder / "chime.wav"), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes(chime().tobytes())
    (folder / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nHear the device,Listen\n")
    (folder / "modules" / "modules.csv").write_text("module_name,module_step,param_1,param_2,param_3\n" + steps)
    return str(folder)


def failed_steps(folder) -> dict:
    report = ET.parse(folder / "execution_output" / "junit_output.xml")
    return {kw.get("name"): kw.get("code") for kw in report.iter("kw") if kw.get("code") and kw.get("name") != "Listen"}


SOUNDS = "Listen,Press By Percentage,50,50,\nListen,Assert Sound,chime.wav,0.6,3\nListen,Assert Silence,0.5,3,\n"


def play(fake: FakeDongle, samples: np.ndarray) -> None:
    start = time.monotonic()
    for at in range(0, len(samples), 256):
        fake.inject_audio(samples[at:at + 256].tobytes(), sample_rate=RATE, source="hfp")
        # A board streams by its own clock: a sleep that runs long must not make the sound late.
        time.sleep(max(0.0, start + (at + 256) / RATE - time.monotonic()))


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
        passed = run_project(project(tmp_path, fake.port, SOUNDS), use_printer=False)
    finally:
        fake.unplug()

    assert (passed, failed_steps(tmp_path)) == (failed_step is None, {failed_step: code} if failed_step else {})


CALL = "Listen,Dial,+15550100,,\nListen,Send Tones,1#,,\nListen,End Call,,,\n"


@pytest.mark.parametrize("hands_free, steps, failed, calls", [
    ("audio", CALL, {}, [("call", "dial", "+15550100"), ("call", "tones", "1#"), ("call", "end")]),
    ("connected", "Listen,Start Assistant,,,\n", {"Start Assistant": "E0405"}, [("call", "assistant", "on")]),
    ("idle", CALL, {"Dial": "E0109"}, [("call", "dial", "+15550100")]),
])
def test_a_suite_uses_the_phone_as_a_headset_does(monkeypatch, tmp_path, hands_free, steps, failed, calls):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setattr("optics_framework.engines.drivers.ble.HEADSET_WAIT_S", 0.5)
    fake = FakeDongle(hfp_state=hands_free)
    try:
        passed = run_project(project(tmp_path, fake.port, steps), use_printer=False)
        sent = [command for command in fake.commands if command[0] == "call"]
    finally:
        fake.unplug()

    assert (passed, failed_steps(tmp_path), sent) == (not failed, failed, calls)


MARKED_FIRST = "enter_text_using_keyboard @:"


@pytest.mark.parametrize("steps, secret, saved, calls", [
    pytest.param(["speak '@:orchid seven lantern'"], "orchid seven lantern", "Speak,${secret_value},", [], id="speak",
                 marks=pytest.mark.skipif(not shutil.which("say"), reason="needs the macOS voice")),
    pytest.param([f"{MARKED_FIRST}9731#", "send_tones 9731#"], "9731#", "Send Tones,${secret_value_2},", [("call", "tones", "9731#")],
                 id="send_tones"),
    pytest.param([f"{MARKED_FIRST}9731#", "dial 9731#"], "9731#", "Dial,${secret_value_2},", [("call", "dial", "9731#")], id="dial"),
    pytest.param([f"{MARKED_FIRST}chime.wav", "assert_sound chime.wav store_as=score"], "chime.wav",
                 "Assert Sound,${secret_value_2},store_as=score", [], id="assert_sound"),
])
def test_optics_live_saves_a_secret_it_says_dials_or_listens_for_only_as_an_element_and_the_case_replays(
    monkeypatch, tmp_path, steps, secret, saved, calls,
):
    """The suite's first case reads the secret from the environment, as the saved steps then need."""
    from optics_framework.helper.live import LiveController

    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setenv("SPOKEN_CODE", secret)
    fake = FakeDongle(hfp_state="audio")
    folder = project(tmp_path, fake.port, "".join(
        f"Listen,Read Data,${{{name}}},ENV:SPOKEN_CODE,raw\n" for name in ("secret_value", "secret_value_2")))

    def device() -> None:
        """The phone plays the chime after each text typed on it."""
        answered = 0
        while fake.plugged:
            if sum(command[0] == "text" for command in fake.commands) > answered:
                answered += 1
                play(fake, chime())
            time.sleep(0.02)

    threading.Thread(target=device, daemon=True).start()
    try:
        live = LiveController(folder)
        try:
            ran = [live.run_keyword(step).status.value for step in steps]
            live.save("Call the bank", "Recorded")
            live.export()
        finally:
            live.teardown()
        recorded = len(fake.commands)
        passed = run_project(folder, use_printer=False)
        sent = [command for command in fake.commands[recorded:] if command[0] == "call"]
    finally:
        fake.unplug()
    left = {path.name: path.read_text(encoding="utf-8") for path in tmp_path.rglob("*.*") if path.suffix in {".csv", ".json", ".log", ".xml"}}

    assert ran == ["PASS"] * len(steps)
    assert [name for name, text in left.items() if any(word in text for word in secret.split())] == []
    assert f"Recorded,{saved}" in left["modules.csv"]
    assert (passed, sent) == (True, calls)


TALK = (
    "Listen,Start Assistant,,,\n"
    "Listen,Speak,What is my balance?,,\n"
    "Listen,Assert Speech,balance is five hundred rupees,all,20\n"
    "Listen,Speak,Thank you,,\n"
    "Listen,Get Speech,20,store_as=reply,\n"
    "Listen,Speak,${reply},,\n"
)


@pytest.fixture(scope="module")
def engines():
    """The local recogniser and a local voice; the journeys that talk are skipped where one of them is missing."""
    pytest.importorskip("faster_whisper")
    from optics_framework.common.factories import TextToSpeechFactory
    from optics_framework.engines.speech_to_text.faster_whisper import FasterWhisper
    try:
        return FasterWhisper({"capabilities": {"language": "en"}}), TextToSpeechFactory.get_driver([{VOICE: {}}]).instances[0]
    except OpticsError as error:
        pytest.skip(f"a speech engine did not load: {error}")


@pytest.mark.parametrize("balance, failed", [
    ("five hundred", {}),
    ("nine hundred", {"Assert Speech": "E0207"}),
])
def test_a_suite_talks_to_the_device_and_hears_what_it_says(monkeypatch, tmp_path, engines, balance, failed):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    recogniser, voice = engines
    fake = FakeDongle(hfp_state="audio")
    replies = [f"Your balance is {balance} rupees.", "You are welcome. Goodbye."]

    def device() -> None:
        heard = 0
        for reply in replies:
            got = heard
            while got == heard or got != len(fake.tx_audio):
                if not fake.plugged:
                    return
                got = len(fake.tx_audio)
                time.sleep(0.4)
            heard = got
            samples, rate = voice.synthesize(reply)
            play(fake, (np.interp(np.arange(0, len(samples), rate / RATE), np.arange(len(samples)), samples) * 32767).astype("<i2"))

    threading.Thread(target=device, daemon=True).start()
    try:
        passed = run_project(project(tmp_path, fake.port, TALK), use_printer=False)
        said = recogniser.transcribe(np.frombuffer(bytes(fake.tx_audio), dtype="<i2") / 32768, fake.hfp_rate)
    finally:
        fake.unplug()

    spoken = ["what is my balance"] if failed else ["what is my balance", "thank you", "you are welcome", "goodbye"]
    assert (passed, failed_steps(tmp_path), [phrase for phrase in spoken if not holds(said, phrase)]) == (not failed, failed, []), said


def test_one_phone_hears_what_the_suite_says_to_the_other(monkeypatch, tmp_path, engines):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    caller, callee = FakeDongle(hfp_state="audio"), FakeDongle(hfp_state="audio")

    def network() -> None:
        sent = 0
        while caller.plugged and callee.plugged:
            spoken = bytes(caller.tx_audio[sent:])
            sent += len(spoken)
            callee.inject_audio(spoken, sample_rate=RATE, source="hfp") if spoken else time.sleep(0.02)

    def device(port) -> str:
        return (
            "    driver_sources:\n"
            "      - ble:\n"
            "          enabled: true\n"
            f"          capabilities: {{port: '{port}', platform: ios, brightness: null, frame: {{width: 1080, height: 2340}}}}\n"
        )

    for folder in ("test_cases", "modules"):
        (tmp_path / folder).mkdir()
    (tmp_path / "config.yaml").write_text(
        "elements_sources: []\n"
        "audio_sources:\n"
        "  - airhand: {enabled: true}\n"
        "speech_to_text:\n"
        "  - faster_whisper: {enabled: true, capabilities: {language: en}}\n"
        f"devices:\n  caller:\n{device(caller.port)}  callee:\n{device(callee.port)}"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step,device\nA call between two phones,Say,caller\nA call between two phones,Hear,callee\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3\n"
        "Say,Speak,The meeting is at half past nine,,\n"
        "Hear,Assert Speech,meeting is at half past nine,all,10\n"
    )
    threading.Thread(target=network, daemon=True).start()
    try:
        passed = run_project(str(tmp_path), use_printer=False)
    finally:
        caller.unplug()
        callee.unplug()

    assert (passed, failed_steps(tmp_path)) == (True, {})


@pytest.mark.parametrize(("platform", "extra_caps", "app", "expected_speech"), [
    ("ios", "launch: [assistant]", "Settings", "open settings"),
    ("android", 'launch: [assistant], assistant_phrase: "Launch {app}", assistant_names: {GPay: "Google Pay"}', "GPay", "launch google pay"),
], ids=["iOS default phrase", "Android custom phrase and spoken name"])
def test_a_suite_launches_an_app_with_the_voice_assistant(monkeypatch, tmp_path, engines, platform, extra_caps, app, expected_speech):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setattr("optics_framework.engines.drivers.ble.APP_OPEN_S", 0.05)
    recogniser, _ = engines
    fake = FakeDongle(hfp_state="audio")
    folder = tmp_path
    (folder / "test_cases").mkdir()
    (folder / "modules").mkdir()
    (folder / "config.yaml").write_text(
        "driver_sources:\n"
        "  - ble:\n"
        "      enabled: true\n"
        f"      capabilities: {{port: '{fake.port}', platform: {platform}, brightness: null, frame: {{width: 1080, height: 2400}}, {extra_caps}}}\n"
        "elements_sources: []\n"
        "audio_sources:\n"
        "  - airhand: {enabled: true}\n"
        "speech_to_text:\n"
        "  - faster_whisper: {enabled: true, capabilities: {language: en}}\n"
        "text_to_speech:\n"
        f"  - {VOICE}: {{enabled: true}}\n"
        "json_log: false\n"
    )
    (folder / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nOpen with assistant,Launch\n")
    (folder / "modules" / "modules.csv").write_text(f"module_name,module_step,param_1\nLaunch,Launch App,{app}\n")
    try:
        passed = run_project(str(folder), use_printer=False)
        said = recogniser.transcribe(np.frombuffer(bytes(fake.tx_audio), dtype="<i2") / 32768, fake.hfp_rate)
        calls = [command for command in fake.commands if command[0] == "call"]
    finally:
        fake.unplug()

    assert (passed, failed_steps(folder), calls, holds(said, expected_speech)) == (True, {}, [("call", "assistant", "on")], True)
