"""Reading the WAV file scrcpy is still writing: its header has no sizes yet and its last sample may be cut."""
import io
import struct
import wave

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.android_audio import pcm_as_wav, recording_options

AUDIO_ONLY = ["--no-control", "--no-audio-playback", "--audio-codec=raw", "--record-format=wav"]

RATE, CHANNELS = 48000, 2
FRAME = 4


def recording_in_progress(frames, cut=0):
    """A stereo 16-bit WAV file as a recorder leaves it before it stops: both sizes 0, ``cut`` bytes of one more frame."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(bytes(range(FRAME)) * frames)
    data = bytearray(out.getvalue())
    data[4:8] = struct.pack("<I", 0)
    data[40:44] = struct.pack("<I", 0)
    return bytes(data) + b"\x01" * cut


def frames_of(wav):
    with wave.open(io.BytesIO(wav), "rb") as recording:
        return recording.getnchannels(), recording.getframerate(), recording.getnframes(), recording.readframes(-1)


@pytest.mark.parametrize("cut", [0, 1, FRAME - 1])
def test_keeps_every_whole_sample_written_so_far(cut):
    assert frames_of(pcm_as_wav(recording_in_progress(480, cut))) == (CHANNELS, RATE, 480, bytes(range(FRAME)) * 480)


@pytest.mark.parametrize("data", [
    pytest.param(b"", id="nothing written yet"),
    pytest.param(b"RIFF\0\0\0\0WAVE", id="only the RIFF header"),
    pytest.param(b"not a wav file at all", id="not a WAV file"),
])
def test_a_recording_without_samples_is_empty(data):
    assert pcm_as_wav(data) == b""


@pytest.mark.parametrize("version_output, window", [
    pytest.param("scrcpy 5.0.1 <https://github.com/Genymobile/scrcpy>\n", ["--no-window"], id="5.0: no window"),
    pytest.param("scrcpy 2.5 <https://github.com/Genymobile/scrcpy>\n", ["--no-window"], id="2.5: the first with --no-window"),
    pytest.param("scrcpy 2.4 <https://github.com/Genymobile/scrcpy>\n", [], id="2.4: --no-window is unknown"),
    pytest.param("", ["--no-window"], id="a version that cannot be read is taken as current"),
])
def test_records_audio_only_with_the_options_the_installed_scrcpy_knows(version_output, window):
    assert recording_options(version_output) == ["--no-video", *window, *AUDIO_ONLY]


@pytest.mark.parametrize("version_output", ["scrcpy 2.2 <https://github.com/Genymobile/scrcpy>", "scrcpy 1.25"])
def test_a_scrcpy_that_cannot_record_wav_asks_for_a_newer_one(version_output):
    with pytest.raises(OpticsError) as failure:
        recording_options(version_output)

    assert failure.value.code == Code.E0501
    assert "needs scrcpy 2.3 or later" in failure.value.message
