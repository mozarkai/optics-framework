"""Checks what a session heard for spoken words, each check after the words the check before it matched."""
import time
from typing import NamedTuple

from optics_framework.common.audio_interface import AudioSourceInterface, Sound
from optics_framework.common.speech_interface import SpeechInterface, SpokenWord
from optics_framework.common.text_match import find_spoken

POLL_S = 0.5
# A match counts once this much sound follows it: an engine may name a word from its first syllable while it is still said.
TAIL_S = 0.3


class Heard(NamedTuple):
    """The sound one check listened to, the words in it, and whether the expected words were among them."""

    sound: Sound
    words: list[SpokenWord]
    found: bool

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)


class Listener:
    """One per session, so a phrase said once passes one check, and speech that began in an earlier step counts."""

    def __init__(self, source: AudioSourceInterface, speech: SpeechInterface) -> None:
        self._source = source
        self._speech = speech
        self._since = 0.0

    def wait_for(self, text: str, timeout: float) -> Heard:
        """Listen up to ``timeout`` seconds for ``text`` among the words said since the previous check.

        Each look transcribes everything since the previous check again, so a phrase cut off by one look is read
        whole by the next. A match counts once ``TAIL_S`` of sound follows it, or on the last look, and moves the
        next check to the end of the matched words. The last look takes its snapshot at or after the deadline,
        with everything since the previous check, so a slow transcription never decides a miss on a snapshot
        taken before the deadline. Only words that ended by the deadline count, so speech said after it still
        fails the check however long the last transcription took. A miss moves the next check to the end of what
        it heard.
        """
        deadline = time.monotonic() + timeout
        cutoff = None  # the deadline on the source's clock, read from the first snapshot
        while True:
            last = time.monotonic() >= deadline
            sound = self._source.heard(self._since)
            if cutoff is None:
                cutoff = sound.end + max(0.0, deadline - time.monotonic())
            words = self._speech.transcribe(sound) if len(sound.samples) else []
            end = find_spoken(((word.text, word.end) for word in words), text)
            in_time = end is not None and sound.start + end <= cutoff
            if in_time and (sound.end - sound.start - end >= TAIL_S or last):
                self._since = sound.start + end
                return Heard(sound, words, True)
            if last:
                self._since = sound.end
                return Heard(sound, words, False)
            time.sleep(min(POLL_S, max(0.0, deadline - time.monotonic())))
