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

from optics_framework.common import fallback  # noqa: E402
from optics_framework.common.error import OpticsError  # noqa: E402
from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
from optics_framework.common.optics_builder import OpticsBuilder  # noqa: E402
from optics_framework.common.speech_match import holds  # noqa: E402
from optics_framework.helper.execute import RunnerArgs, dry_run_project, run_project  # noqa: E402
from tests.units.fakes import ScriptedModel  # noqa: E402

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


def dry_run(folder, use_printer) -> bool:
    return dry_run_project(RunnerArgs(folder_path=folder, use_printer=use_printer))


def failure_text(folder) -> str:
    return " ".join(ET.parse(folder / "execution_output" / "junit_output.xml").getroot().itertext())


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


@pytest.mark.parametrize("step, code, reason", [
    ("Assert Sound,chimee.wav", "E0501", "The sound file 'chimee.wav' is not in the project"),
    ("Assert Sound,chime.wav,60", "E0403", "threshold must be a number from 0.01 to 1, and it is '60'"),
    ("Assert Sound,${chimes},60", "E0403", "threshold must be a number from 0.01 to 1, and it is '60'"),
    ("Assert Sound,chime.wav,last=500", "E0403", "last=500 is more than the 120 seconds that audio_buffer_s keeps"),
    ("Assert Silence,20", "E0403", "duration=20 is longer than timeout=15"),
    ("Assert Silence,0.1,timeout=${reply}", "E0403", "duration must be a number from 0.2 to 3600, and it is '0.1'"),
    ("Assert Silence,duration=${reply},timeout=9999", "E0403", "timeout must be a number from 0 to 3600, and it is '9999'"),
    ("Assert Speech,hello,evry", "E0205", "Invalid rule. Use 'any' or 'all'."),
    ("Assert Speech,chime.wav", "E0403", "Assert Speech takes the words to hear"),
    ("Get Speech,timeout=${wait}", "E0403", "timeout must be a number from 0 to 3600, and it is '30s'"),
    ("Speak,missing.wav", "E0501", "The sound file 'missing.wav' is not in the project"),
    ("Dial,call me", "E0403", "A number to dial has digits, +, * and #, and it is 'call me'"),
    ("Send Tones,12x", "E0403", "Tones are the keys 0 to 9, * and #, and they are '12x'"),
])
def test_a_dry_run_refuses_an_audio_step_as_the_run_does(monkeypatch, tmp_path, step, code, reason):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    fake = FakeDongle(hfp_state="audio")
    folder = project(tmp_path, fake.port, f"Listen,Evaluate,reply,9+1\nListen,{step}\n")
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID,Element_ID_2\nchimes,chime.wav,bell.wav\nwait,30s,\n")
    try:
        for judge in (dry_run, run_project):
            assert not judge(folder, use_printer=False)
            assert failed_steps(tmp_path) == {step.split(",")[0]: code}
            assert reason in failure_text(tmp_path)
    finally:
        fake.unplug()


def test_a_dry_run_passes_an_audio_step_that_a_run_can_pass(tmp_path):
    folder = project(tmp_path, "/dev/no-board", (
        "Listen,Assert Sound,chime.wav,0.6,3\n"
        "Listen,Assert Sound,${chimes},last=5\n"
        "Listen,Assert Silence\n"
        "Listen,Assert Speech,hello,${rules}\n"
        "Listen,Get Speech,20,store_as=reply\n"
        "Listen,Speak,${reply}\n"
        "Listen,Dial,${reply}\n"
        "Listen,Get Speech,timeout=${outer}\n"
        "Listen,Assert Speech,${options},15\n"
        "Listen,Speak,${many}\n"
        "Listen,Assert Speech,You said ${reply},timeout=${reply}\n"
        "Listen,Assert Sound,${reply},60\n"
        "Listen,Send Tones,1#\n"
        "Listen,Condition,1==1,Define\n"
        "Listen,Speak,${greeting}\n"
        "Define,Get Speech,20,store_as=caller\n"
    ))
    # A run goes on to the next rule after one that is misspelled.
    values = {
        "chimes": ["chime.wav", "bell.wav"], "rules": ["evry", "any"], "greeting": ["Hello ${caller}"],
        "outer": ["${alias}"], "alias": ["${reply}"], "options": ["hello", "timeout=0"],
        # A run stops at its attempt limit, before the last one.
        "many": ["hello"] * fallback.MAX_ATTEMPTS + ["Hello ${missing}"],
    }
    header = ["Element_Name", *(f"Element_ID_{n}" for n in range(len(values["many"])))]
    (tmp_path / "elements.csv").write_text("\n".join(",".join(row) for row in [header, *([name, *ids] for name, ids in values.items())]))

    assert (dry_run(folder, use_printer=False), failed_steps(tmp_path)) == (True, {})


PHRASE = "Listen,Assert Speech,balance is five hundred rupees,timeout=1,{or_means}\n"
SAME = {"verdict": "true", "reason": "500 rupees is the balance."}


class Recogniser:
    def __init__(self, text):
        self.instances, self.text = [self], text

    def transcribe(self, samples, rate):
        return self.text


@pytest.mark.parametrize("said, or_means, replies, failed, asked", [
    ("There are 500 rupees in your account.", "or_means=true", [SAME], {}, 1),
    ("Your balance is 500 rupees.", "or_means=true", [SAME], {}, 0),
    ("There are 900 rupees in your account.", "or_means=true", [{"verdict": "false", "reason": "It is 900."}], {"Assert Speech": "E0207"}, 1),
    ("Please hold.", "or_means=true", [{"verdict": "cannot_judge", "reason": "No balance."}], {"Assert Speech": "E0207"}, 1),
    ("There are 500 rupees in your account.", "or_means=true", [RuntimeError("503")], {"Assert Speech": "E0207"}, 1),
    ("There are 500 rupees in your account.", "", [SAME], {"Assert Speech": "E0207"}, 0),
    ("There are 500 rupees in your account.", "or_means=true", None, {"Assert Speech": "E0207"}, 0),
    ("Your balance is 500 rupees.", "or_means=true", None, {}, 0),
], ids=["same meaning", "same words", "another amount", "cannot judge", "no answer", "not asked for", "no llm", "same words, no llm"])
def test_a_suite_can_accept_the_same_meaning_in_other_words(monkeypatch, tmp_path, said, or_means, replies, failed, asked):
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setattr("optics_framework.api.audio_keyword.SpeechToTextFactory.get_driver", lambda config: Recogniser(said))
    llm = ScriptedModel(*replies or [])
    monkeypatch.setattr(OpticsBuilder, "get_llm", lambda self: InstanceFallback([llm]) if replies else None)
    fake = FakeDongle(hfp_state="audio")

    def device() -> None:
        while TAP not in fake.commands and fake.plugged:
            time.sleep(0.02)
        play(fake, noise(0.3))

    threading.Thread(target=device, daemon=True).start()
    try:
        passed = run_project(project(tmp_path, fake.port, "Listen,Press By Percentage,50,50,\n" + PHRASE.format(or_means=or_means)), use_printer=False)
    finally:
        fake.unplug()

    report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
    assert (passed, failed_steps(tmp_path), len(llm.prompts)) == (not failed, failed, asked)
    assert ("Passed by meaning, not by words" in report) is (passed and asked == 1)
    assert ("Assert Speech needs an LLM" in report) is (replies is None and not passed)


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
