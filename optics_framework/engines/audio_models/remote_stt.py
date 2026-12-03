import io
import os
from typing import Any, List, Optional
from urllib.parse import urlsplit, urlunsplit

import requests

from optics_framework.common.audio_interface import (
    AudioClip,
    AudioInterface,
    AudioSegment,
    AudioTranscript,
)
from optics_framework.common.error import Code, OpticsError


def _redact_url(url: str) -> str:
    """Strip userinfo, query parameters, and fragments from a URL before logging or raising."""
    try:
        parts = urlsplit(url)
        host = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return "<invalid-url>".split("?", 1)[0].split("#", 1)[0]


class RemoteSTTAudio(AudioInterface):
    """Speech-to-text client for a remote or self-hosted Whisper-compatible HTTP endpoint."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        url = config.get("url") or caps.get("url")
        if not url:
            raise OpticsError(
                Code.E0501,
                message="The 'remote_stt' audio engine requires a 'url' in config.",
            )
        self.url = str(url).rstrip("/")
        self.model = str(caps.get("model", "whisper-1"))
        self.timeout_s = float(caps.get("timeout_s", 30.0))
        self.default_language: Optional[str] = caps.get("language")
        if "api_key" in caps:
            self.api_key: Optional[str] = caps["api_key"] or None
        elif caps.get("allow_env_key", True):
            self.api_key = os.getenv(
                str(caps.get("api_key_env", "OPTICS_STT_API_KEY"))
            )
        else:
            self.api_key = None

    def transcribe(
        self, audio: AudioClip | bytes, language: Optional[str] = None
    ) -> AudioTranscript:
        raw = audio.data if isinstance(audio, AudioClip) else audio
        lang = language or self.default_language
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data: dict[str, str] = {"model": self.model}
        if lang:
            data["language"] = lang
        files = {"file": ("audio.wav", io.BytesIO(raw), "audio/wav")}
        try:
            with requests.Session() as sess:
                sess.trust_env = False
                resp = sess.post(
                    self.url,
                    headers=headers,
                    data=data,
                    files=files,
                    timeout=self.timeout_s,
                )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError(
                    f"Expected JSON object from remote STT, got {type(payload).__name__}."
                )
            text = str(payload.get("text") or "").strip()
            segments: List[AudioSegment] = [
                AudioSegment(
                    text=str(seg.get("text") or "").strip(),
                    start_s=float(seg.get("start") or 0.0),
                    end_s=float(seg.get("end") or 0.0),
                )
                for seg in (payload.get("segments") or [])
                if isinstance(seg, dict)
            ]
            parsed_language = payload.get("language") or lang
        except Exception as exc:
            raise OpticsError(
                Code.E0601,
                message=f"Remote STT request to '{_redact_url(self.url)}' failed: {type(exc).__name__}",
            ) from None

        return AudioTranscript(
            text=text,
            segments=segments,
            language=parsed_language,
        )
