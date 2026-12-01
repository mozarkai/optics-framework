from typing import Any

import cv2
import numpy as np
from google.api_core.client_options import ClientOptions
from google.cloud import vision
from google.cloud.vision_v1 import ImageAnnotatorClient

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.google_credentials import service_account_credentials
from optics_framework.common.text_interface import TextInterface

Detection = tuple[list[tuple[int, int]], str, float | None]


def _word_detection(word: Any) -> Detection | None:
    """Convert one ``full_text_annotation`` word into ``(bbox, text, confidence)``."""
    bounding_box = getattr(word, "bounding_box", None)
    vertices = getattr(bounding_box, "vertices", None) or ()
    if len(vertices) < 4:
        return None
    text = "".join(getattr(symbol, "text", "") for symbol in (getattr(word, "symbols", None) or ()))
    if not text:
        return None
    confidence = getattr(word, "confidence", None)
    score = float(confidence) if confidence is not None else None
    return ([(v.x, v.y) for v in vertices], text, score)


def _iter_words(full_text_annotation: Any):
    """Yield every word node across pages, blocks and paragraphs."""
    for page in getattr(full_text_annotation, "pages", None) or ():
        blocks = getattr(page, "blocks", None) or ()
        paragraphs = (p for block in blocks for p in (getattr(block, "paragraphs", None) or ()))
        for paragraph in paragraphs:
            yield from getattr(paragraph, "words", None) or ()


def _extract_full_text_detections(full_text_annotation: Any) -> list[Detection]:
    """Extract word-level detections with confidence scores from ``full_text_annotation``."""
    entries = (_word_detection(word) for word in _iter_words(full_text_annotation))
    return [entry for entry in entries if entry is not None]


def _extract_annotation_detections(text_annotations: Any) -> list[Detection]:
    """Fallback extraction from ``text_annotations[1:]`` when ``full_text_annotation`` has no pages."""
    detections: list[Detection] = []
    for annotation in list(text_annotations)[1:]:
        bounding_poly = getattr(annotation, "bounding_poly", None)
        vertices = getattr(bounding_poly, "vertices", None) or ()
        if len(vertices) >= 4:
            detections.append(([(v.x, v.y) for v in vertices], annotation.description, None))
    return detections


class GoogleVisionHelper(TextInterface):
    """OCR helper using the Google Cloud Vision API with per-word confidence scores."""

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
        self._context = vision.ImageContext(
            text_detection_params=vision.TextDetectionParams(
                enable_text_detection_confidence_score=True,
            )
        )

    def _annotator(self) -> ImageAnnotatorClient:
        if self._client is None:
            self._client = ImageAnnotatorClient()
        return self._client

    def detect_text(self, frame: np.ndarray) -> tuple[str, list[Detection]]:
        """Detect text in ``frame`` and return ``(detected_text, results)``.

        Each result is ``(bbox, text, confidence)`` where ``bbox`` holds the four
        ``(x, y)`` corner tuples and ``confidence`` comes from Google Vision's
        opt-in ``full_text_annotation`` word confidence score.
        """
        if frame is None or not isinstance(frame, np.ndarray):
            raise ValueError("Invalid frame provided. Ensure it's a valid NumPy array.")

        _, encoded_image = cv2.imencode('.jpg', frame)
        image = vision.Image(content=encoded_image.tobytes())

        response = self._annotator().text_detection(image=image, image_context=self._context)
        results = _extract_full_text_detections(getattr(response, "full_text_annotation", None))
        if not results:
            results = _extract_annotation_detections(getattr(response, "text_annotations", None) or ())

        return " ".join(text for _, text, _ in results), results
