from typing import Any, Dict, List, Optional, Sequence, Tuple

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.google_credentials import service_account_credentials
from optics_framework.common.text_interface import TextInterface
import cv2
import numpy as np
from google.api_core.client_options import ClientOptions
from google.cloud import vision
from google.cloud.vision_v1 import ImageAnnotatorClient


def _language_hints(caps: Dict[str, Any]) -> List[str]:
    """``capabilities.language_hints`` as a list, also accepting one or more comma-separated ``language`` codes."""
    hints = caps.get("language_hints", caps.get("language"))
    if not hints:
        return []
    if isinstance(hints, str):
        return [code.strip() for code in hints.split(",") if code.strip()]
    return [str(code) for code in hints]


class GoogleVisionHelper(TextInterface):
    """OCR with the Google Cloud Vision API.

    The client is built once, from ``capabilities.api_key``, the service account file in
    ``capabilities.credentials_path``, or Application Default Credentials, and
    ``capabilities.language_hints`` is passed to every read.
    """

    runs_locally = False  # each read is a call to a remote service

    def __init__(self, config=None):
        """Use ``capabilities.api_key`` or the service account file in ``capabilities.credentials_path``, else Application Default Credentials."""
        caps = (config or {}).get("capabilities") or {}
        api_key, credentials_path = caps.get("api_key"), caps.get("credentials_path")
        if api_key and credentials_path:
            raise OpticsError(Code.E0501, message="google-vision: set capabilities.api_key or credentials_path, not both.")
        self._client: ImageAnnotatorClient | None = None
        if api_key:
            self._client = ImageAnnotatorClient(client_options=ClientOptions(api_key=api_key))
        elif credentials_path:
            self._client = ImageAnnotatorClient(credentials=service_account_credentials(credentials_path))
        hints = _language_hints(caps)
        self._context = vision.ImageContext(language_hints=hints) if hints else None

    def _annotator(self) -> ImageAnnotatorClient:
        if self._client is None:
            self._client = ImageAnnotatorClient()
        return self._client

    def _read(self, image: vision.Image) -> Sequence[Any]:
        """The word annotations for ``image``, the full-text block at index 0 dropped."""
        request: Dict[str, Any] = {"image": image}
        if self._context is not None:
            request["image_context"] = self._context
        return self._annotator().text_detection(**request).text_annotations[1:]

    def detect_text(self, frame: np.ndarray) -> Optional[Tuple[str, List[Tuple[List[Tuple[int, int]], str, Optional[float]]]]]:
        """Detect text in ``frame`` and return ``(detected_text, results)``.

        Each result is ``(bbox, text, confidence)``, where ``bbox`` is the word's four
        ``(x, y)`` corners. Confidence is ``None``: the Vision API's text detection
        does not report one.
        """
        if frame is None or not isinstance(frame, np.ndarray):
            raise ValueError("Invalid frame provided. Ensure it's a valid NumPy array.")

        _, encoded_image = cv2.imencode('.jpg', frame)
        image = vision.Image(content=encoded_image.tobytes())

        results: List[Tuple[List[Tuple[int, int]], str, Optional[float]]] = []
        for word in self._read(image):
            vertices = word.bounding_poly.vertices
            if len(vertices) >= 4:
                results.append(([(v.x, v.y) for v in vertices], word.description, None))

        return ' '.join(text for _, text, _ in results), results
