from abc import ABC, abstractmethod
from typing import Optional


class SpeechInterface(ABC):
    """
    Abstract base class for speech-to-text engines.

    An engine turns a recording into text and nothing more: deciding whether the text
    says what a test expects belongs to the keyword, so every engine matches the same way.
    Implementers live under ``engines/speech_models``, one module per config key.
    """

    @abstractmethod
    def transcribe(self, wav: bytes, timeout_s: Optional[float] = None) -> str:
        """
        Return the words spoken in ``wav``, an uncompressed WAV recording, or an empty string for silence.

        :param wav: The recording, header included.
        :param timeout_s: The most time the engine may take, when the caller has a deadline; None for the engine's own.
        """
