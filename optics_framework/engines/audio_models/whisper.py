import os
import tempfile
from typing import Any, List, Optional

from optics_framework.common.audio_interface import (
    AudioClip,
    AudioInterface,
    AudioSegment,
    AudioTranscript,
    missing_audio_extra_error,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

try:
    import whisper

    _IMPORT_ERROR: Optional[Exception] = None
except ImportError as exc:  # pragma: no cover - exercised only without optional extra
    whisper = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc


class WhisperAudio(AudioInterface):
    """Local on-device speech-to-text using ``openai-whisper``."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        if whisper is None:
            raise missing_audio_extra_error("whisper", "openai-whisper", _IMPORT_ERROR)
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        model_name = str(caps.get("model_size", "base"))
        device = caps.get("device")
        self.default_language: Optional[str] = caps.get("language")
        try:
            self._model = whisper.load_model(model_name, device=device)
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message=f"Failed to load whisper model '{model_name}'.",
                cause=exc,
            ) from exc

    def transcribe(
        self, audio: AudioClip | bytes, language: Optional[str] = None
    ) -> AudioTranscript:
        raw = audio.data if isinstance(audio, AudioClip) else audio
        lang = language or self.default_language
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_path = tmp.name
                tmp.write(raw)
            kwargs: dict[str, Any] = {}
            if lang:
                kwargs["language"] = lang
            result = self._model.transcribe(tmp_path, **kwargs)
            if not isinstance(result, dict):
                raise ValueError(
                    f"Expected dict result from whisper, got {type(result).__name__}."
                )
            segments: List[AudioSegment] = [
                AudioSegment(
                    text=str(seg.get("text") or "").strip(),
                    start_s=float(seg.get("start") or 0.0),
                    end_s=float(seg.get("end") or 0.0),
                )
                for seg in (result.get("segments") or [])
                if isinstance(seg, dict)
            ]
            text = str(result.get("text") or "").strip()
            parsed_language = result.get("language") or lang
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message="whisper transcription failed.",
                cause=exc,
            ) from exc
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError as exc:
                    internal_logger.debug("Could not delete temp audio file '%s': %s", tmp_path, exc)
        return AudioTranscript(
            text=text,
            segments=segments,
            language=parsed_language,
        )
