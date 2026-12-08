"""Words to speech with the voice of the operating system: macOS ``say``, which needs nothing installed."""
import os
import shutil
import subprocess  # nosec B404 - runs the system's own speech program with a fixed argument list
import tempfile
import wave
from typing import Optional

import numpy as np

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.speech_interface import TextToSpeechInterface

RATE = 16000
TIMEOUT_S = 60


class SystemVoice(TextToSpeechInterface):
    def __init__(self, config: Optional[dict] = None) -> None:
        self._say = shutil.which("say")
        if self._say is None:
            raise OpticsError(
                Code.E0501,
                message="system_voice needs the macOS say program, and this system has none",
                hint="Enable the kokoro engine in text_to_speech; install it with: optics setup --install kokoro",
            )
        self._voice: Optional[str] = ((config or {}).get("capabilities") or {}).get("voice")

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "speech.wav")
            voice = ["-v", self._voice] if self._voice else []
            command = [self._say, *voice, "-o", path, f"--data-format=LEI16@{RATE}", "--", text]
            try:
                subprocess.run(command, check=True, capture_output=True, timeout=TIMEOUT_S)  # nosec B603
                with wave.open(path, "rb") as file:
                    data = file.readframes(file.getnframes())
            except (subprocess.SubprocessError, OSError, wave.Error) as error:
                raise OpticsError(Code.E0801, message="The system voice did not make the speech", cause=error) from error
        return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768, RATE
