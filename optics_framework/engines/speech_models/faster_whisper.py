"""Speech to text with Whisper on CTranslate2, on this computer: the sound never leaves it."""
from typing import Any

from optics_framework.common.audio_interface import Sound
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.speech_interface import SpeechInterface, SpokenWord

try:
    from faster_whisper import WhisperModel

    _IMPORT_ERROR: Exception | None = None
except ImportError as exc:
    WhisperModel = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc

SAMPLE_RATE = 16000


class FasterWhisper(SpeechInterface):
    """Whisper through faster-whisper.

    ``capabilities``: ``model`` (default ``base``; a size such as ``small.en``, or the folder of a converted model),
    ``language`` (such as ``en`` or ``hi``; default: detected from the speech), ``device`` (default ``cpu``)
    and ``compute_type`` (default ``int8``). A model size downloads from Hugging Face once, on first use.
    ``cuda`` and ``auto`` are opt-in: an NVIDIA driver without the CUDA runtime libraries makes ``auto`` pick a
    GPU that cannot run the model.
    """

    def __init__(self, config: dict[str, Any] | None = None):
        if WhisperModel is None:
            raise OpticsError(
                Code.E0601, message="The faster_whisper speech engine is not installed.", cause=_IMPORT_ERROR,
                hint="optics setup --install faster-whisper",
            )
        caps = (config or {}).get("capabilities") or {}
        model = caps.get("model", "base")
        self._language: str | None = caps.get("language")
        try:
            self._model = WhisperModel(model, device=caps.get("device", "cpu"), compute_type=caps.get("compute_type", "int8"))
        except Exception as e:
            raise OpticsError(Code.E0601, message=f"faster_whisper cannot load the model '{model}'.", cause=e) from e

    def transcribe(self, sound: Sound) -> list[SpokenWord]:
        audio = sound.at_rate(SAMPLE_RATE).samples
        segments, _info = self._model.transcribe(audio, language=self._language, word_timestamps=True, vad_filter=True)
        return [SpokenWord(word.word.strip(), word.start, word.end) for segment in segments for word in segment.words or ()]
