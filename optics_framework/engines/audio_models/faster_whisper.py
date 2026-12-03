import io
from typing import Any, List, Optional

from optics_framework.common.audio_interface import (
    AudioClip,
    AudioInterface,
    AudioSegment,
    AudioTranscript,
    missing_audio_extra_error,
)
from optics_framework.common.error import Code, OpticsError

try:
    from faster_whisper import WhisperModel

    _IMPORT_ERROR: Optional[Exception] = None
except ImportError as exc:  # pragma: no cover - exercised only without optional extra
    WhisperModel = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc


class FasterWhisperAudio(AudioInterface):
    """Local on-device speech-to-text using ``faster-whisper``."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        if WhisperModel is None:
            raise missing_audio_extra_error("faster_whisper", "faster-whisper", _IMPORT_ERROR)
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        model_size = str(caps.get("model_size", "base"))
        device = str(caps.get("device", "cpu"))
        compute_type = str(caps.get("compute_type", "int8"))
        self.vad_filter = bool(caps.get("vad_filter", True))
        self.default_language: Optional[str] = caps.get("language")
        try:
            self._model = WhisperModel(model_size, device=device, compute_type=compute_type)
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message=f"Failed to load faster-whisper model '{model_size}'.",
                cause=exc,
            ) from exc

    def transcribe(
        self, audio: AudioClip | bytes, language: Optional[str] = None
    ) -> AudioTranscript:
        raw = audio.data if isinstance(audio, AudioClip) else audio
        lang = language or self.default_language
        try:
            segments_iter, info = self._model.transcribe(
                io.BytesIO(raw),
                language=lang,
                vad_filter=self.vad_filter,
            )
            segments: List[AudioSegment] = []
            parts: List[str] = []
            for seg in segments_iter:
                raw_text = getattr(seg, "text", None) or ""
                if raw_text:
                    parts.append(raw_text)
                segments.append(
                    AudioSegment(
                        text=raw_text.strip(),
                        start_s=float(getattr(seg, "start", None) or 0.0),
                        end_s=float(getattr(seg, "end", None) or 0.0),
                        confidence=1.0,
                    )
                )
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message="faster-whisper transcription failed.",
                cause=exc,
            ) from exc
        return AudioTranscript(
            text="".join(parts).strip(),
            segments=segments,
            language=getattr(info, "language", lang),
        )
