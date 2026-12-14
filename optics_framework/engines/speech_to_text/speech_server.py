"""Speech to words through a server with the OpenAI transcription request format, local or in the cloud."""
import io
import os
import wave
from typing import Optional
from urllib.parse import urlsplit

import numpy as np
import requests

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.llm_interface import api_key, request_timeout_s
from optics_framework.common.speech_interface import SpeechToTextInterface

URL_ENV = "OPTICS_SPEECH_SERVER_URL"
# The key of this variable goes only to the host that issued it; another server gets the key that its config names.
KEY_HOST, KEY_ENV = "api.openai.com", "OPENAI_API_KEY"


class SpeechServer(SpeechToTextInterface):
    def __init__(self, config: Optional[dict] = None) -> None:
        config = config or {}
        self._caps = config.get("capabilities") or {}
        self._url = config.get("url") or self._caps.get("url") or os.environ.get(URL_ENV)
        if not self._url:
            raise OpticsError(Code.E0501, message=f"speech_server needs the url of its transcription endpoint, in config.yaml or in {URL_ENV}")
        address = urlsplit(str(self._url))
        if address.scheme not in ("http", "https") or not address.hostname:
            raise OpticsError(Code.E0501, message="The url of speech_server is an http or https address")
        its_own = address.scheme == "https" and address.hostname == KEY_HOST
        self._key = api_key(self._caps, KEY_ENV) if its_own or "api_key_env" in self._caps else self._caps.get("api_key")

    def transcribe(self, samples: np.ndarray, rate: int) -> str:
        file = io.BytesIO()
        with wave.open(file, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
        fields = {"model": self._caps.get("model") or "whisper-1", **({"language": self._caps["language"]} if self._caps.get("language") else {})}
        try:
            reply = requests.post(  # nosec B113 - the timeout is the last argument
                self._url,
                headers={"Authorization": f"Bearer {self._key}"} if self._key else {},
                files={"file": ("speech.wav", file.getvalue(), "audio/wav")},
                data=fields,
                timeout=request_timeout_s(self._caps),
            )
            reply.raise_for_status()
            answer = reply.json()
            if not isinstance(answer, dict) or not isinstance(answer.get("text"), str):
                raise ValueError("the answer is not a JSON object with a text")
            return answer["text"].strip()
        except (requests.RequestException, ValueError) as error:
            raise OpticsError(Code.E0801, message="The speech server did not return a transcript", cause=error) from error
