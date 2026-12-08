"""Speech to words with a Whisper model inside this process."""
import threading
from typing import Any, Optional

import numpy as np

from optics_framework.common.audio_recorder import SPEECH_RATE, at_rate
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.speech_interface import SpeechToTextInterface

try:
    from faster_whisper import WhisperModel
    _import_error: Optional[ImportError] = None
except ImportError as error:  # pragma: no cover - the engine reports the missing extra when it is built
    WhisperModel = None
    _import_error = error

MODELS = ("tiny", "base", "small", "medium", "large-v3", "turbo")
# A model answers with text for a clip this short even when it holds no speech.
SHORTEST_S = 0.5
_models: dict[str, Any] = {}
_lock = threading.Lock()


def _model(name: str) -> Any:
    """One model per name for the process: every session shares it, and one transcription runs at a time."""
    with _lock:
        if name not in _models:
            try:
                _models[name] = WhisperModel(name, compute_type="int8")
            except Exception as error:  # noqa: BLE001 - a download or a load fails for many causes that are one to the user
                raise OpticsError(Code.E0501, message=f"faster_whisper could not load its '{name}' model", cause=error) from error
        return _models[name]


class FasterWhisper(SpeechToTextInterface):
    def __init__(self, config: Optional[dict] = None) -> None:
        if WhisperModel is None:
            raise OpticsError(
                Code.E0501,
                message="The faster_whisper speech engine needs the faster-whisper package; install it with: optics setup --install faster_whisper",
                cause=_import_error,
            )
        capabilities = (config or {}).get("capabilities") or {}
        model = capabilities.get("model", "base")
        if model not in MODELS:
            raise OpticsError(Code.E0501, message=f"faster_whisper: model is one of {', '.join(MODELS)}, and it is '{model}'")
        self._language: Optional[str] = capabilities.get("language")
        self._model: Any = _model(model)

    def transcribe(self, samples: np.ndarray, rate: int) -> str:
        if len(samples) < SHORTEST_S * rate:
            return ""
        with _lock:
            segments, _ = self._model.transcribe(
                at_rate(samples, rate, SPEECH_RATE).astype(np.float32), language=self._language, vad_filter=True, condition_on_previous_text=False)
            return " ".join(segment.text.strip() for segment in segments).strip()
