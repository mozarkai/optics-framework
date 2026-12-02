"""Sound.at_rate: a speech engine that needs another rate gets the same pitch at the same loudness."""
import numpy as np
import pytest

from optics_framework.common.audio_interface import Sound


def _tone(pitch, rate, seconds=0.5):
    return (0.5 * np.sin(2 * np.pi * pitch * np.arange(int(seconds * rate)) / rate)).astype(np.float32)


@pytest.mark.parametrize(("rate", "pitch"), [
    pytest.param(48000, 440.0, id="a microphone's rate"),
    pytest.param(22050, 1000.0, id="a rate that does not divide evenly"),
    pytest.param(8000, 3000.0, id="a lower rate"),
])
def test_a_resampled_sound_keeps_its_pitch_and_loudness(rate, pitch):
    sound = Sound(_tone(pitch, rate), rate, start=2.0).at_rate(16000)

    assert (sound.rate, sound.start, len(sound.samples)) == (16000, 2.0, 8000)
    heard = np.fft.rfftfreq(len(sound.samples), 1 / 16000)[np.abs(np.fft.rfft(sound.samples)).argmax()]
    assert abs(heard - pitch) <= 2
    assert np.abs(sound.samples).max() == pytest.approx(0.5, abs=0.02)


def test_a_pitch_above_the_new_rate_drops_out_instead_of_folding_into_speech():
    sound = Sound(_tone(12000.0, 48000), 48000, start=0.0).at_rate(16000)

    assert np.abs(sound.samples).max() < 0.01
