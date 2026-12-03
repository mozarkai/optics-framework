import io
import math
import threading
import wave
from typing import Any, Optional

import numpy as np

from optics_framework.common.audio_interface import (
    AudioClip,
    AudioSourceInterface,
    missing_audio_extra_error,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

try:
    import sounddevice as sd

    _IMPORT_ERROR: Optional[Exception] = None
except ImportError as exc:  # pragma: no cover - exercised only without optional extra
    sd = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc


_CAPTURE_LOCK = threading.Lock()


def _pcm16_to_wav(frames: np.ndarray, sample_rate: int, channels: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(np.ascontiguousarray(frames, dtype=np.int16).tobytes())
    return buf.getvalue()


class MicrophoneAudioSource(AudioSourceInterface):
    """Captures audio from a host microphone or system loopback device via ``sounddevice``."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        if sd is None:
            raise missing_audio_extra_error("microphone", "sounddevice", _IMPORT_ERROR)
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        self.sample_rate = int(caps.get("sample_rate", 16000))
        self.channels = int(caps.get("channels", 1))
        if self.sample_rate <= 0:
            raise OpticsError(
                Code.E0501,
                message=f"Microphone sample_rate must be positive, got {self.sample_rate}.",
            )
        if self.channels <= 0:
            raise OpticsError(
                Code.E0501,
                message=f"Microphone channels must be positive, got {self.channels}.",
            )
        self.device = caps.get("device")

    def capture(self, duration_s: float = 5.0) -> AudioClip:
        if not math.isfinite(duration_s) or duration_s <= 0:
            raise OpticsError(
                Code.E0403,
                message=f"Audio capture duration must be a finite positive number, got {duration_s!r}.",
            )
        frame_count = max(1, int(round(duration_s * self.sample_rate)))
        try:
            with _CAPTURE_LOCK:
                recording = sd.rec(
                    frame_count,
                    samplerate=self.sample_rate,
                    channels=self.channels,
                    dtype="int16",
                    device=self.device,
                )
                sd.wait()
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message="Failed to capture audio from microphone/loopback device.",
                cause=exc,
            ) from exc
        wav_bytes = _pcm16_to_wav(recording, self.sample_rate, self.channels)
        return AudioClip(
            data=wav_bytes,
            sample_rate=self.sample_rate,
            channels=self.channels,
            duration_s=duration_s,
            source="microphone",
        )

    def close(self) -> None:
        if sd is not None:
            with _CAPTURE_LOCK:
                try:
                    sd.stop()
                except Exception as exc:
                    internal_logger.debug("Ignoring sounddevice stop error: %s", exc)
