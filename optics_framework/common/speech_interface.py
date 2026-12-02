from abc import ABC, abstractmethod
from typing import NamedTuple

from optics_framework.common.audio_interface import Sound


class SpokenWord(NamedTuple):
    """A word as a speech engine heard it, timed in seconds from the start of the sound it was given."""

    text: str
    start: float
    end: float


class SpeechInterface(ABC):
    """Turns the speech in a sound into words, on this computer."""

    @abstractmethod
    def transcribe(self, sound: Sound) -> list[SpokenWord]:
        """The words spoken in ``sound``, in the order they were said."""
