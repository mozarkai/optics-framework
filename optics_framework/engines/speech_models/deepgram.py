from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.llm_interface import api_key as config_api_key, request_timeout_s
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.speech_interface import SpeechInterface

_HOSTED_URL = "https://api.deepgram.com"
_DEFAULT_API_KEY_ENV = "DEEPGRAM_API_KEY"
_DEFAULT_MODEL = "nova-3"


class DeepgramSpeech(SpeechInterface):
    """
    Deepgram's pre-recorded transcription API.

    Without a ``url`` the audio goes to Deepgram's hosted API, which needs a key. With one, it goes
    to a self-hosted Deepgram server at that address, so the audio stays on the team's own network
    and the key is optional.
    """

    def __init__(self, config: dict[str, Any] | None = None):
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        self.base_url: str = config.get("url") or _HOSTED_URL
        self.key = config_api_key(caps, _DEFAULT_API_KEY_ENV)
        if not self.key and self.base_url == _HOSTED_URL:
            raise OpticsError(
                Code.E0501,
                message="The 'deepgram' speech engine found no API key: set capabilities.api_key or "
                f"{caps.get('api_key_env', _DEFAULT_API_KEY_ENV)}, or a url for a self-hosted server.",
            )
        if self.key and urlsplit(self.base_url).scheme == "http":
            internal_logger.warning(
                "The 'deepgram' speech engine sends its API key unencrypted to %s; use an https:// url to keep it private.",
                self.base_url,
            )
        self.timeout_s = request_timeout_s(caps)
        self.params = {"model": caps.get("model", _DEFAULT_MODEL), "smart_format": "true"}
        if caps.get("language"):
            self.params["language"] = str(caps["language"])
        internal_logger.debug("Deepgram speech engine at %s with model '%s'", self.base_url, self.params["model"])

    def transcribe(self, wav: bytes, timeout_s: float | None = None) -> str:
        headers = {"Content-Type": "audio/wav"}
        if self.key:
            headers["Authorization"] = f"Token {self.key}"
        limit = self.timeout_s if timeout_s is None else min(self.timeout_s, timeout_s)
        try:
            response = requests.post(
                urljoin(self.base_url.rstrip("/") + "/", "v1/listen"),
                params=self.params, headers=headers, data=wav, timeout=limit,
            )
            response.raise_for_status()
            alternatives = response.json()["results"]["channels"][0]["alternatives"]
            if not alternatives:
                return ""
            transcript = alternatives[0]["transcript"]
            if not isinstance(transcript, str):
                raise TypeError(f"the transcript is {type(transcript).__name__}, not text")
            return transcript
        except requests.RequestException as e:
            raise OpticsError(Code.E0801, message="Deepgram could not transcribe the recording.", cause=e) from e
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise OpticsError(Code.E0801, message="Deepgram sent a reply without a transcript.", cause=e) from e
