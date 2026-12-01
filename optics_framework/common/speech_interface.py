from abc import ABC, abstractmethod


class SpeechInterface(ABC):
    """
    Abstract base class for speech-to-text engines.

    An engine turns a recording into text and nothing more: deciding whether the text
    says what a test expects belongs to the keyword, so every engine matches the same way.
    Implementers live under ``engines/speech_models``, one module per config key.
    """

    @abstractmethod
    def transcribe(self, wav: bytes) -> str:
        """
        Return the words spoken in ``wav``, an uncompressed WAV recording, or an empty string for silence.

        :param wav: The recording, header included.
        """
