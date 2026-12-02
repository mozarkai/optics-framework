from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional

from optics_framework.common.error import Code, OpticsError


def missing_audio_extra_error(
    engine: str, package: str, import_error: Optional[Exception] = None
) -> OpticsError:
    """Return a user-facing E0601 error when an optional audio dependency is missing."""
    detail = f" Underlying import error: {import_error}" if import_error is not None else ""
    return OpticsError(
        Code.E0601,
        message=(
            f"The '{engine}' audio engine requires the optional dependency '{package}'. "
            f"Install it with: pip install 'optics-framework[{engine}]' "
            f"(or: poetry install --extras {engine}).{detail}"
        ),
    )


@dataclass(frozen=True)
class AudioClip:
    """Captured audio payload in WAV format."""

    data: bytes
    sample_rate: int = 16000
    channels: int = 1
    duration_s: float = 0.0
    source: str = ""


@dataclass(frozen=True)
class AudioSegment:
    """A timed segment within a transcription."""

    text: str
    start_s: float = 0.0
    end_s: float = 0.0
    confidence: float = 1.0


@dataclass(frozen=True)
class AudioTranscript:
    """Result of transcribing an :class:`AudioClip`."""

    text: str
    segments: List[AudioSegment] = field(default_factory=list)
    language: Optional[str] = None


class AudioSourceInterface(ABC):
    """Abstract base class for capturing audio from a device or stream."""

    ACCEPTS_ANY_DRIVER: bool = False
    REQUIRED_DRIVER_TYPE: Optional[str] = None

    @abstractmethod
    def capture(self, duration_s: float = 5.0) -> AudioClip:
        """Capture up to ``duration_s`` seconds of audio as a WAV-encoded :class:`AudioClip`."""
        raise NotImplementedError

    def close(self) -> None:
        """Release any open audio device or stream handles."""


class AudioInterface(ABC):
    """Abstract base class for local or remote speech-to-text engines."""

    @abstractmethod
    def transcribe(
        self, audio: AudioClip | bytes, language: Optional[str] = None
    ) -> AudioTranscript:
        """Transcribe WAV audio bytes or an :class:`AudioClip` into an :class:`AudioTranscript`."""
        raise NotImplementedError
