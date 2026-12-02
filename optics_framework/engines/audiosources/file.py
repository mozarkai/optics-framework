import io
import os
import wave
from typing import Any, List, Optional

from optics_framework.common.audio_interface import AudioClip, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError


def _wav_metadata(data: bytes) -> tuple[int, int, float]:
    with wave.open(io.BytesIO(data), "rb") as wf:
        sample_rate = wf.getframerate()
        channels = wf.getnchannels()
        frames = wf.getnframes()
        duration_s = frames / float(sample_rate) if sample_rate > 0 else 0.0
    return sample_rate, channels, duration_s


class FileAudioSource(AudioSourceInterface):
    """Reads pre-recorded WAV audio from a file path or sequence of files."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        path = caps.get("path") or config.get("path")
        paths = caps.get("paths") or config.get("paths")
        if paths and isinstance(paths, list):
            self._paths: List[str] = [str(p) for p in paths]
        elif path:
            self._paths = [str(path)]
        else:
            raise OpticsError(
                Code.E0501,
                message="The 'file' audio source requires capabilities.path or capabilities.paths.",
            )
        self._index = 0

    def capture(self, duration_s: float = 5.0) -> AudioClip:
        _ = duration_s
        if self._index >= len(self._paths):
            path = self._paths[-1]
        else:
            path = self._paths[self._index]
            self._index += 1
        if not os.path.isfile(path):
            raise OpticsError(Code.E0501, message=f"Audio file not found: {path}")
        try:
            with open(path, "rb") as f:
                data = f.read()
            sample_rate, channels, wav_duration = _wav_metadata(data)
        except (OSError, EOFError, wave.Error) as exc:
            raise OpticsError(
                Code.E0601,
                message=f"Failed to read WAV audio from '{path}'.",
                cause=exc,
            ) from exc
        return AudioClip(
            data=data,
            sample_rate=sample_rate,
            channels=channels,
            duration_s=wav_duration,
            source="file",
        )
