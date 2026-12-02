import numpy as np
import pytest

from optics_framework.common import listener as listener_module
from optics_framework.common.audio_interface import AudioSourceInterface, Sound
from optics_framework.common.listener import Listener
from optics_framework.common.speech_interface import SpeechInterface, SpokenWord
from tests.units.fakes import FakeTime

RATE = 100


class ScriptedSource(AudioSourceInterface):
    """An input whose clock is the fake clock: it has heard everything up to ``clock.now``."""

    def __init__(self, clock):
        self.clock = clock

    def heard(self, since: float) -> Sound:
        first = int(since * RATE)
        return Sound(np.zeros(max(0, int(self.clock.now * RATE) - first), np.float32), RATE, first / RATE)


class SlowSpeech(SpeechInterface):
    """Hears ``said`` as (word, start, end) on the source's clock, and takes ``delay`` seconds per transcription."""

    def __init__(self, clock, said, delay):
        self.clock, self.said, self.delay = clock, said, delay

    def transcribe(self, sound: Sound) -> list[SpokenWord]:
        self.clock.sleep(self.delay)
        return [SpokenWord(word, start - sound.start, end - sound.start)
                for word, start, end in self.said if sound.start <= start and end <= sound.end]


@pytest.fixture
def clock(monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(listener_module, "time", fake)
    return fake


@pytest.mark.parametrize("said_until, found", [(4.0, True), (6.0, False)])
def test_a_slow_transcription_counts_only_words_said_by_the_deadline(clock, said_until, found):
    # Each transcription takes 3 s, so the last look of a 5 s check hears sound past the deadline.
    said = [("payment", said_until - 0.8, said_until - 0.4), ("done", said_until - 0.4, said_until)]
    listener = Listener(ScriptedSource(clock), SlowSpeech(clock, said, delay=3.0))

    heard = listener.wait_for("Payment done", timeout=5)

    assert heard.found is found
    assert heard.sound.end > 5  # the last look still read everything, so a slow engine cannot fake a miss
