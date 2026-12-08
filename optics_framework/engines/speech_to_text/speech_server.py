"""Speech to words through a server with the OpenAI transcription request format, local or in the cloud."""
import io
import os
import wave
from typing import Optional

import numpy as np
import requests

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.llm_interface import api_key, request_timeout_s
from optics_framework.common.speech_interface import SpeechToTextInterface

URL_ENV = "OPTICS_SPEECH_SERVER_URL"


class SpeechServer(SpeechToTextInterface):
    def __init__(self, config: Optional[dict] = None) -> None:
        config = config or {}
        self._caps = config.get("capabilities") or {}
        self._url = config.get("url") or self._caps.get("url") or os.environ.get(URL_ENV)
        if not self._url:
            raise OpticsError(Code.E0501, message=f"speech_server needs the url of its transcription endpoint, in config.yaml or in {URL_ENV}")

    def transcribe(self, samples: np.ndarray, rate: int) -> str:
        file = io.BytesIO()
        with wave.open(file, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
        key = api_key(self._caps, "OPENAI_API_KEY")
        fields = {"model": self._caps.get("model", "whisper-1"), **({"language": self._caps["language"]} if "language" in self._caps else {})}
        try:
            reply = requests.post(  # nosec B113 - the timeout is the last argument
                self._url,
                headers={"Authorization": f"Bearer {key}"} if key else {},
                files={"file": ("speech.wav", file.getvalue(), "audio/wav")},
                data=fields,
                timeout=request_timeout_s(self._caps),
            )
            reply.raise_for_status()
            return str(reply.json().get("text", "")).strip()
        except (requests.RequestException, ValueError) as error:
            raise OpticsError(Code.E0801, message="The speech server did not return a transcript", cause=error) from error
