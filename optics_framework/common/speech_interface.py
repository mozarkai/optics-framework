"""The two engine families of speech: one turns sound into words, the other turns words into sound."""
from abc import ABC, abstractmethod

import numpy as np


class SpeechToTextInterface(ABC):
    @abstractmethod
    def transcribe(self, samples: np.ndarray, rate: int) -> str:
        """The words in mono ``samples`` (from -1 to 1); an empty string when there is no speech."""


class TextToSpeechInterface(ABC):
    @abstractmethod
    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        """``text`` as mono samples from -1 to 1, and their rate."""
