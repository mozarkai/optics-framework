"""A new audio user's setup: configure writes the audio sections, and doctor says what is wrong and what to do next."""
import sys

import pytest
import yaml

from optics_framework.helper import doctor
from optics_framework.helper.config_manager import configure

airhand = pytest.importorskip("airhand")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty")

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402

PHONE = ("AA:BB:CC:DD:EE:01", "Test Phone")
BLE = "  - ble: {{enabled: true, capabilities: {{{board}, platform: android, frame: {{width: 1080, height: 2400}}}}}}\n"


def _project(tmp_path, text: str) -> str:
    (tmp_path / "config.yaml").write_text(text)
    return str(tmp_path)


def _board_project(tmp_path, board: str) -> str:
    return _project(tmp_path, f"driver_sources:\n{BLE.format(board=board)}elements_sources: []\naudio_sources:\n  - airhand: {{enabled: true}}\n")


def _rows(folder: str, section: str) -> dict[str, doctor.Check]:
    return {row.name: row for title, rows in doctor.diagnose(folder).sections if title == section for row in rows}


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)


@pytest.mark.parametrize(("phone", "status", "detail", "hint"), [
    ({}, "ok", "media link connected, hands-free link connected, call channel closed, call idle; the phone plays nothing now; with Test Phone", ""),
    ({"hfp_state": "audio"}, "ok", "call channel open", ""),
    ({"a2dp_state": "idle"}, "warn", "the phone plays from its own speaker", "turn on media audio for it"),
    ({"hfp_state": "idle"}, "warn", "Speak, the assistant and calls cannot run", "turn on calls for it"),
    ({"a2dp_state": "idle", "hfp_state": "idle"}, "warn", "media link idle, hands-free link idle", "turn on media audio and calls"),
    ({"firmware": f"{_dongle.FIRMWARE} 0.2.1"}, "warn", "Run: airhand setup", "Run: airhand setup"),
], ids=["both links", "call channel open", "no media link", "no hands-free link", "no sound link", "old firmware"])
def test_doctor_reads_the_phones_sound_links_from_the_board(tmp_path, phone, status, detail, hint):
    with FakeDongle(hosts=[PHONE], **phone) as fake:
        row = _rows(_board_project(tmp_path, f"port: '{fake.port}'"), "Audio")["audio: airhand"]
    assert (row.status, detail in row.detail + row.hint, hint in row.hint) == (status, True, True)


def test_doctor_leaves_a_board_that_a_running_session_holds(tmp_path):
    with FakeDongle(hosts=[PHONE]) as fake, airhand.Dongle(port=fake.port):
        rows = {**_rows(_board_project(tmp_path, f"port: '{fake.port}'"), "Bluetooth"),
                **_rows(str(tmp_path), "Audio")}
    assert (rows["ble dongle"].status, rows["ble dongle"].hint) == ("warn", "Stop that session, then run optics doctor again to check the board.")
    assert (rows["audio: airhand"].status, rows["audio: airhand"].detail) == ("info", "not checked, because the board did not open")


def test_doctor_without_a_board_says_to_plug_it_in(tmp_path):
    diagnosis = doctor.diagnose(_board_project(tmp_path, "serial: NOT-PLUGGED-IN"))
    rows = {row.name: row for _, rows in diagnosis.sections for row in rows}
    assert rows["audio: airhand"].status == "info"
    assert "Plug in the ESP32; airhand list shows the boards that are plugged in." in diagnosis.blocking


PLAYWRIGHT = "driver_sources:\n  - playwright: {enabled: true}\nelements_sources:\n  - playwright_find_element: {enabled: true}\n"


@pytest.mark.parametrize(("audio", "detail"), [
    ("audio_sources:\n  - airhand: {enabled: true}\n", "no ble driver is enabled"),
    ("audio_sources:\n  - android_playback: {enabled: true}\n", "no appium driver is enabled"),
    ("audio_sources:\n  - speaker: {enabled: true}\n", "audio_sources has no entry named 'speaker'; the names are: airhand, android_playback, host_sound"),
    ("audio_sources:\n  - host_sound: {enabled: true}\n", "host_sound has no capabilities.input and no capabilities.output"),
    ("audio_sources:\n  - host_sound: {enabled: true, capabilities: {output: Desk}}\ntext_to_speech:\n  - say: {enabled: true}\n",
     "text_to_speech has no entry named 'say'"),
], ids=["airhand with no board", "android playback without appium", "unknown source", "host_sound with no device", "unknown engine"])
def test_doctor_fails_an_audio_config_that_cannot_run(tmp_path, audio, detail):
    rows = [row for row in doctor.validate_project(_project(tmp_path, PLAYWRIGHT + audio)) if row.name == "config: audio"]
    assert [(row.status, detail in row.detail) for row in rows] == [("fail", True)]


BLUETOOTH = ("bluetooth", "android", "", "1080", "2400", "none", "n", "INFO")


@pytest.mark.parametrize(("answer", "sections"), [
    ("board", {"audio_sources": ["airhand"], "speech_to_text": ["faster_whisper"],
               "text_to_speech": ["system_voice" if sys.platform == "darwin" else "kokoro"]}),
    ("no", {}),
])
def test_configure_writes_the_audio_that_the_user_picks(tmp_path, typed, answer, sections):
    typed(*BLUETOOTH, answer)
    configure(str(tmp_path))
    written = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert {key: [next(iter(entry)) for entry in written[key]] for key in sections if key in written} == sections
    assert set(written) & {"audio_sources", "speech_to_text", "text_to_speech"} == set(sections)
    assert [row.status for row in doctor.validate_project(str(tmp_path)) if row.name == "config: audio"] == (["ok"] if sections else [])


@pytest.mark.parametrize(("config", "row_name", "status"), [
    ("driver_sources:\n  - ble: {enabled: true, capabilities: {platform: android, frame: {width: 1080, height: 2400}, launch: [assistant]}}\nelements_sources: []\n",
     "config: audio", "fail"),
    ("driver_sources:\n  - ble: {enabled: true, capabilities: {platform: ios, frame: {width: 1080, height: 2400}, launch: [assistant]}}\nelements_sources: []\naudio_sources:\n  - host_sound: {enabled: true, capabilities: {output: Desk}}\n",
     "config: audio", "fail"),
    ("driver_sources:\n  - ble: {enabled: true, capabilities: {platform: macos, frame: {width: 1080, height: 2400}, launch: [assistant]}}\nelements_sources: []\naudio_sources:\n  - airhand: {enabled: true}\n",
     "config: ble settings", "fail"),
    ("driver_sources:\n  - ble: {enabled: true, capabilities: {platform: ios, frame: {width: 1080, height: 2400}, assistant_phrase: Open}}\nelements_sources: []\n",
     "config: ble settings", "fail"),
    ("driver_sources:\n  - ble: {enabled: true, capabilities: {platform: android, frame: {width: 1080, height: 2400}, launch: [assistant]}}\nelements_sources: []\naudio_sources:\n  - airhand: {enabled: true}\n",
     "config: audio", "ok"),
], ids=["assistant without audio_sources", "assistant with host_sound only", "assistant on desktop", "phrase without placeholder", "assistant with airhand"])
def test_doctor_checks_ble_assistant_launch_config(tmp_path, config, row_name, status):
    rows = [row for row in doctor.validate_project(_project(tmp_path, config)) if row.name == row_name]
    assert [row.status for row in rows] == [status]
