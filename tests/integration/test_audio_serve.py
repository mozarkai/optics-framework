"""A remote client of optics serve hears and speaks to a device through airhand's fake board, and cannot make the server read its own sound or files."""
import base64
import io
import sys
import threading
import time
import wave

import numpy as np
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("airhand")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty")

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402

from optics_framework.common import expose_api  # noqa: E402
from tests.integration.test_audio_journey import RATE, TAP, chime, play  # noqa: E402
from tests.integration.test_audio_journey import engines as speech_engines  # noqa: E402, F401
from tests.integration.test_devices_sdk import _until  # noqa: E402

FRAME = {"width": 1080, "height": 2340}


@pytest.fixture
def boards(monkeypatch):
    """Two fake boards that the server lists by their USB serials, as an operator lists the boards plugged into it."""
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    fakes = [FakeDongle(hfp_state="audio", serial_number=serial) for serial in ("FAKE0001", "FAKE0002")]
    ports = {fake.serial_number: fake.port for fake in fakes}
    monkeypatch.setattr(_dongle, "port_of", ports.get)
    monkeypatch.setenv(expose_api.ENV_BLE_SERIALS, ",".join(ports))
    yield fakes
    expose_api.session_manager.terminate_all()
    for fake in fakes:
        fake.unplug()


def _ble(fake: FakeDongle) -> list:
    return [{"ble": {"capabilities": {"serial": fake.serial_number, "platform": "ios", "brightness": None, "frame": FRAME}}}]


def _wav(samples: np.ndarray, width: int = 2) -> str:
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(width)
        file.setframerate(RATE)
        file.writeframes(samples.tobytes())
    return base64.b64encode(out.getvalue()).decode()


def _step(client: TestClient, session_id: str, keyword: str, **params):
    return client.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword, "params": params})


def _start(client: TestClient, body: dict):
    started = client.post("/v1/sessions/start", json=body)
    assert started.status_code == 200, started.text
    return started.json()


def test_a_remote_client_finds_and_plays_an_uploaded_recording_and_reads_the_last_seconds(boards):
    fake = boards[0]

    def phone() -> None:
        while TAP not in fake.commands and fake.plugged:
            time.sleep(0.02)
        play(fake, chime())

    threading.Thread(target=phone, daemon=True).start()
    with TestClient(expose_api.app) as client:
        session_id = _start(client, {"driver_sources": _ble(fake), "elements_sources": [], "audio_sources": ["airhand"]})["session_id"]
        uploaded = client.post(f"/v1/sessions/{session_id}/recordings", json={"name": "chime.wav", "audio_base64": _wav(chime())})
        _step(client, session_id, "Press By Percentage", percent_x="50", percent_y="50")
        found = _step(client, session_id, "Assert Sound", sound="chime.wav", threshold="0.6", timeout="5")
        def whole_window() -> bool:
            # The board's link comes up after the recorder starts, so the first full window can open on that gap.
            headers = client.get(f"/v1/sessions/{session_id}/audio?last=3").headers
            return (headers.get("x-audio-cut"), headers.get("x-audio-gaps")) == ("false", "")

        whole = _until(whole_window)
        recent = client.get(f"/v1/sessions/{session_id}/audio?last=3")
        before = len(fake.tx_audio)
        spoken = _step(client, session_id, "Speak", speech="chime.wav")
        sent = len(fake.tx_audio) - before
        server_file = _step(client, session_id, "Assert Sound", sound="./chime.wav", timeout="1")
        too_long = client.get(f"/v1/sessions/{session_id}/audio?last=500")

    with wave.open(io.BytesIO(recent.content), "rb") as file:
        seconds, width = file.getnframes() / file.getframerate(), file.getsampwidth()
        loudest = np.abs(np.frombuffer(file.readframes(file.getnframes()), dtype="<i2")).max() / 32768
    assert (uploaded.status_code, found.status_code, spoken.status_code, whole) == (200, 200, 200, True)
    assert (recent.headers["content-type"], recent.headers["x-audio-gaps"], width) == ("audio/wav", "", 2)
    assert seconds == pytest.approx(3, abs=0.05)
    assert loudest > 0.2
    assert sent >= len(chime()) * 2 * fake.hfp_rate // RATE * 0.9
    assert (server_file.status_code, server_file.json()["detail"]["code"]) == (400, "E0501")
    assert (too_long.status_code, too_long.json()["detail"]["code"]) == (400, "E0403")


def test_a_remote_client_reads_the_words_the_device_said(boards, speech_engines):  # noqa: F811
    _, voice = speech_engines
    fake = boards[0]
    samples, rate = voice.synthesize("Your balance is five hundred rupees.")
    with TestClient(expose_api.app) as client:
        session_id = _start(client, {
            "driver_sources": _ble(fake), "elements_sources": [], "audio_sources": ["airhand"],
            "speech_to_text": [{"faster_whisper": {"capabilities": {"language": "en"}}}],
        })["session_id"]
        play(fake, (np.interp(np.arange(0, len(samples), rate / RATE), np.arange(len(samples)), samples) * 32767).astype("<i2"))
        said = _step(client, session_id, "Get Speech", timeout="20")
        missed = _step(client, session_id, "Assert Speech", phrases="nine hundred", timeout="3")

    assert said.status_code == 200, said.text
    assert "500" in said.json()["data"]["result"]
    assert missed.json()["detail"]["code"] == "E0207"
    assert "500 rupees" in missed.json()["detail"]["message"]


@pytest.mark.parametrize("name, audio, reason", [
    ("chime.mp3", _wav(chime()), "ends in .wav"),
    ("chime.wav", _wav((chime() // 256 + 128).astype("u1"), width=1), "16-bit"),
    ("long.wav", _wav(np.zeros(61 * RATE, dtype="<i2")), "from 0 to 60 s"),
    ("noise.wav", base64.b64encode(b"not a wav file").decode(), "not a WAV file"),
])
def test_a_recording_is_refused_unless_it_is_a_short_16_bit_wav_file(boards, name, audio, reason):
    with TestClient(expose_api.app) as client:
        session_id = _start(client, {"driver_sources": _ble(boards[0]), "elements_sources": []})["session_id"]
        refused = client.post(f"/v1/sessions/{session_id}/recordings", json={"name": name, "audio_base64": audio})

    assert (refused.status_code, reason in refused.json()["detail"]) == (400, True)


@pytest.mark.parametrize("sound, refused", [
    ({"audio_sources": ["android_playback"]}, "android_playback: a remote session cannot record"),
    ({"audio_sources": [{"host_sound": {"capabilities": {"input": "USB Mic"}}}]}, "host_sound: a remote session cannot record"),
    ({"speech_to_text": [{"speech_server": {"url": "http://10.0.0.1/v1/audio/transcriptions"}}]}, "speech_server: a remote session sets only"),
    ({"speech_to_text": [{"speech_server": {"capabilities": {"api_key_env": "HOME"}}}]}, "speech_server: a remote session sets only"),
    ({"devices": {"PH1": {"driver_sources": ["playwright"], "audio_sources": ["host_sound"]}}}, "host_sound: a remote session cannot record"),
    ({"devices": {"PH1": {"driver_sources": ["playwright"], "speech_to_text": [{"faster_whisper": {"url": "http://10.0.0.1"}}]}}},
     "faster_whisper: a remote session sets only"),
], ids=["android playback", "host sound", "speech server url", "speech server key from the server's environment", "host sound of a device", "engine url of a device"])
def test_a_remote_session_cannot_choose_what_the_server_hears_with_or_reads_from(sound, refused):
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={"driver_sources": ["playwright"], **sound})

    assert (started.status_code, started.json()["detail"]["code"]) == (400, "E0501")
    assert refused in started.json()["detail"]["message"]


def test_each_device_of_a_start_call_records_through_its_own_board(boards):
    devices = {"PH1": {"driver_sources": _ble(boards[0])}, "PH2": {"driver_sources": _ble(boards[1]), "audio_sources": []}}
    speech = [{"faster_whisper": {"capabilities": {"model": "base", "language": "en"}}}]
    with TestClient(expose_api.app) as client:
        started = _start(client, {"elements_sources": [], "audio_sources": ["airhand"], "speech_to_text": speech, "devices": devices})
        first, second = (started["devices"][name]["session_id"] for name in ("PH1", "PH2"))
        assert _until(lambda: client.get(f"/v1/sessions/{first}/audio?last=0.5").status_code == 200)
        silent = client.get(f"/v1/sessions/{second}/audio?last=0.5")
        whole = client.get(f"/v1/sessions/{started['session_id']}/audio?last=0.5")

    assert (silent.status_code, silent.json()["detail"]["code"]) == (400, "E0501")
    assert (whole.status_code, whole.json()["detail"]["code"]) == (400, "E0501")
