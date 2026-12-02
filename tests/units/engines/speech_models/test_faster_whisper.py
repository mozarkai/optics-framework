"""faster_whisper on a laptop whose NVIDIA driver is installed without the CUDA runtime libraries."""
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.common.audio_interface import Sound
from optics_framework.engines.speech_models import faster_whisper as whisper_engine


class DriverOnlyLaptop:
    """``WhisperModel`` where CUDA is visible but cuBLAS is missing, as ctranslate2 behaves there."""

    def __init__(self, _model, device, compute_type):
        self.device = "cuda" if device == "auto" else device

    def transcribe(self, _audio, **_options):
        if self.device == "cuda":
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
        word = SimpleNamespace(word=" Payment", start=0.1, end=0.5)
        return iter([SimpleNamespace(words=[word])]), SimpleNamespace(language="en")


@pytest.fixture(autouse=True)
def laptop(monkeypatch):
    monkeypatch.setattr(whisper_engine, "WhisperModel", DriverOnlyLaptop)


SOUND = Sound(np.zeros(16000, np.float32), 16000, start=0.0)


def test_the_default_runs_on_the_cpu_where_a_gpu_cannot_run_the_model():
    assert [word.text for word in whisper_engine.FasterWhisper({}).transcribe(SOUND)] == ["Payment"]


@pytest.mark.parametrize("device", ["auto", "cuda"])
def test_a_gpu_is_used_only_when_the_project_asks_for_it(device):
    engine = whisper_engine.FasterWhisper({"capabilities": {"device": device}})

    with pytest.raises(RuntimeError, match="cublas"):
        engine.transcribe(SOUND)
