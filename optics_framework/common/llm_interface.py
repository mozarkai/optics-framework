import json
import os
import math
from abc import ABC, abstractmethod
from typing import Optional, List, Dict, Any

from optics_framework.common.error import OpticsError, Code


def missing_extra_error(engine: str, package: str, import_error: Exception | None) -> OpticsError:
    return OpticsError(
        Code.E0601,
        message=(
            f"The '{engine}' LLM engine requires the optional dependency '{package}'. "
            f"Install it with: pip install 'optics-framework[{engine}]' "
            f"(or: poetry install --extras {engine}). "
            f"Underlying import error: {import_error}"
        ),
    )


def request_timeout_s(caps: dict[str, Any]) -> float:
    """Seconds one request may take (``capabilities.timeout_s``), so a hung call raises."""
    value = caps.get("timeout_s", 60.0)
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        timeout = 0.0
    if not math.isfinite(timeout) or timeout <= 0:
        raise OpticsError(Code.E0601, message=f"capabilities.timeout_s must be a finite positive number, got {value!r}.")
    return timeout


def api_key(caps: dict[str, Any], default_env: str) -> str | None:
    """``capabilities.api_key``, else the variable named by ``capabilities.api_key_env`` (default ``default_env``)."""
    return caps.get("api_key") or os.getenv(caps.get("api_key_env", default_env))


def image_mime_type(data: bytes) -> str:
    """Sniff a common image mime type from magic bytes, or ``audio/wav`` for the clip an engine that hears gets.

    Callers may send PNG, JPEG, WebP or GIF, and providers need the real type.
    Raises ``ValueError`` when the format cannot be identified.
    """
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    raise ValueError(
        f"Unrecognised image format (first 8 bytes: {data[:8]!r}). "
        "Supported formats: PNG, JPEG, GIF, WebP."
    )


class LLMInterface(ABC):
    """
    Abstract base class for multimodal LLM engines.

    The contract is deliberately generic (text prompt, optional images, optional
    structured-JSON output) so the same engine can be reused by features beyond the
    natural-language ``optics live`` agent. Implementers wrap a concrete provider SDK
    (``gemini``, ``openai``, ``anthropic`` under ``engines/llm_models``).
    """

    # True for an engine whose ``generate`` takes a WAV clip among ``images`` and listens to it.
    HEARS = False

    @abstractmethod
    def generate(
        self,
        prompt: str,
        images: Optional[List[bytes]] = None,
        system: Optional[str] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: Optional[float] = None,
    ) -> str:
        """Return the model's text response.

        ``images`` are raw encoded image bytes (PNG/JPEG, not base64 or numpy) so the
        interface stays SDK-agnostic. When ``response_schema`` (a JSON schema) is
        provided, the engine forces JSON output and returns a JSON document string.
        """
        raise NotImplementedError

    def generate_json(
        self,
        prompt: str,
        response_schema: Dict[str, Any],
        images: Optional[List[bytes]] = None,
        system: Optional[str] = None,
        *,
        temperature: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Convenience wrapper: call :meth:`generate` in JSON mode and parse the result.

        Concrete (non-abstract) so every engine inherits consistent JSON handling.
        Raises ``OpticsError`` (``Code.E0801``) if the model returns undecodable JSON.
        """
        text = self.generate(
            prompt,
            images=images,
            system=system,
            response_schema=response_schema,
            temperature=temperature,
        )
        try:
            return json.loads(text)
        except (ValueError, TypeError) as exc:
            raise OpticsError(
                Code.E0801,
                message=f"LLM returned non-JSON output: {text[:200]}",
            ) from exc
