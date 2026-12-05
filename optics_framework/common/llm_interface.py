import json
import math
import os
from abc import ABC, abstractmethod
from typing import Optional, List, Dict, Any

import cv2

from optics_framework.common.error import OpticsError, Code
from optics_framework.common.image_decode import decode_image
from optics_framework.common.logging_config import internal_logger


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
    except (TypeError, ValueError):
        timeout = 0.0
    if timeout <= 0:
        raise OpticsError(Code.E0601, message=f"capabilities.timeout_s must be a positive number, got {value!r}.")
    return timeout


def api_key(caps: dict[str, Any], default_env: str) -> str | None:
    """``capabilities.api_key``, else the variable named by ``capabilities.api_key_env`` (default ``default_env``)."""
    return caps.get("api_key") or os.getenv(caps.get("api_key_env", default_env))


def image_mime_type(data: bytes) -> str:
    """Sniff a common image mime type from magic bytes.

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
    raise ValueError(
        f"Unrecognised image format (first 8 bytes: {data[:8]!r}). "
        "Supported formats: PNG, JPEG, GIF, WebP."
    )


def max_image_pixels(caps: dict[str, Any]) -> int | None:
    """Most pixels an image sent to the model may have (``capabilities.max_image_pixels``); ``None`` sends images as they are."""
    value = caps.get("max_image_pixels")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise OpticsError(Code.E0601, message=f"capabilities.max_image_pixels must be a positive integer, got {value!r}.")
    return value


def capped_image(data: bytes, max_pixels: int) -> bytes:
    """``data`` scaled down by area to at most ``max_pixels``, aspect ratio kept, as PNG.

    An image that already fits, or that cannot be decoded, is returned unchanged.
    """
    try:
        frame = decode_image(data)
    except OpticsError as exc:
        internal_logger.debug("Image sent to the LLM uncapped: %s", exc.message)
        return data
    height, width = frame.shape[:2]
    scale = math.sqrt(max_pixels / (width * height))
    if scale >= 1:
        return data
    # Rounding down keeps the product under the cap; bounding each side covers a side held at one pixel.
    size = (min(max(1, int(width * scale)), max_pixels), min(max(1, int(height * scale)), max_pixels))
    ok, buffer = cv2.imencode(".png", cv2.resize(frame, size, interpolation=cv2.INTER_AREA))
    return buffer.tobytes() if ok else data


class LLMInterface(ABC):
    """
    Abstract base class for multimodal LLM engines.

    The contract is deliberately generic (text prompt, optional images, optional
    structured-JSON output) so the same engine can be reused by features beyond the
    natural-language ``optics live`` agent. Implementers wrap a concrete provider SDK
    (``gemini``, ``openai``, ``anthropic`` under ``engines/llm_models``).
    """

    max_image_pixels: int | None = None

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
        """
        Return the model's text response.

        :param prompt: The user prompt.
        :param images: Optional raw image bytes (PNG/JPEG). Kept as bytes (not base64 or
                       numpy) so the interface stays SDK-agnostic.
        :param system: Optional system instruction.
        :param response_schema: Optional JSON schema. When provided the engine forces JSON
                                output and the returned string is a JSON document.
        :param temperature: Optional sampling temperature override.
        :return: The model response text (a JSON document when ``response_schema`` is set).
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
        """
        Convenience wrapper: call :meth:`generate` in JSON mode and parse the result.

        Concrete (non-abstract) so every engine inherits consistent JSON handling. With
        ``max_image_pixels`` set, each image is first scaled down to at most that many pixels.

        :raises OpticsError: ``Code.E0801`` if the model returns undecodable JSON.
        """
        if images and self.max_image_pixels is not None:
            images = [capped_image(image, self.max_image_pixels) for image in images]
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
