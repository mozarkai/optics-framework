import base64
from collections import OrderedDict
import os
import threading
import numpy as np
import cv2
from typing import Optional
from optics_framework.common import utils
from optics_framework.common.error import OpticsError
from optics_framework.common.image_decode import decode_image, read_image
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import TemplateData
from optics_framework.common.text_match import find_text

_TEMPLATE_CACHE_MAXSIZE = 128
_TEMPLATE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_TEMPLATE_CACHE_MAX_ENTRY_BYTES = 16 * 1024 * 1024
_TemplateKey = tuple[str, int, int]


class _BoundedTemplateCache:
    """Thread-safe LRU template cache bounded by both entry count and decoded bytes."""

    def __init__(self, max_entries: int, max_bytes: int, max_entry_bytes: int) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._lock = threading.Lock()
        self._entries: OrderedDict[_TemplateKey, np.ndarray] = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def get_or_load(self, resolved_path: str, mtime_ns: int, size: int) -> np.ndarray:
        """Return a fresh copy of ``resolved_path``, caching entries within byte limits."""
        key = (resolved_path, mtime_ns, size)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                return cached.copy()

        decoded = read_image(resolved_path)
        if decoded.nbytes > self._max_entry_bytes or decoded.nbytes > self._max_bytes:
            return decoded

        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                return existing.copy()
            self._entries[key] = decoded
            self._total_bytes += decoded.nbytes
            while len(self._entries) > self._max_entries or self._total_bytes > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._total_bytes -= evicted.nbytes
            return decoded.copy()


_template_cache = _BoundedTemplateCache(
    _TEMPLATE_CACHE_MAXSIZE,
    _TEMPLATE_CACHE_MAX_BYTES,
    _TEMPLATE_CACHE_MAX_ENTRY_BYTES,
)


def load_template(element: str, template_data: Optional[TemplateData] = None) -> np.ndarray:
    """
    Load a template image using dynamic template mapping.

    :param element: The name of the template image file.
    :type element: str
    :param template_data: TemplateData containing image mappings. Must be provided.
    :type template_data: Optional[TemplateData]

    :return: The template image as a NumPy array.
    :rtype: np.ndarray

    :raises ValueError: If the template is not found or cannot be read.
    :raises OpticsError: E0304 when the template is too large or not a valid image.
    """
    if template_data is None:
        raise ValueError("Template data is required. Pass it from the session.templates.")

    template_path = template_data.get_template_path(element)
    if not template_path:
        raise ValueError(f"Template '{element}' not found in template data")

    try:
        resolved_path = os.path.realpath(template_path)
        stat = os.stat(resolved_path)
        return _template_cache.get_or_load(resolved_path, stat.st_mtime_ns, stat.st_size)
    except OSError as e:
        raise ValueError(f"Failed to load template from path: {template_path}") from e


def _as_frame(image: np.ndarray | str | bytes) -> np.ndarray:
    if isinstance(image, np.ndarray):
        return image.copy()
    return decode_image(base64.b64decode(image) if isinstance(image, str) else bytes(image))


def save_match_annotation(
    image: np.ndarray | str | bytes, matches, name: str, output_dir: Optional[str]
) -> None:
    """Save ``image`` (array, base64 or encoded bytes) with each ``(center, (top_left, bottom_right))`` drawn.

    Does nothing, not even decode, without ``output_dir``; a failure is logged, never raised.
    """
    if not output_dir:
        return
    try:
        annotated = _as_frame(image)
        for center, (top_left, bottom_right) in matches:
            cv2.rectangle(annotated, top_left, bottom_right, (0, 255, 0), 2)
            cv2.circle(annotated, center, 5, (0, 0, 255), -1)
        utils.save_screenshot(annotated, name, output_dir=output_dir)
    except (OpticsError, ValueError, cv2.error) as e:
        internal_logger.debug("Annotated screenshot not saved: %s", e)


def match_and_annotate(
    ocr_results,
    target_texts,
    found_status,
    frame: np.ndarray,
    strict: bool = False,
) -> np.ndarray:
    """Mark each target found in ``ocr_results`` in ``found_status`` and draw its first match on a copy of ``frame``."""
    annotated_frame = frame.copy()
    for target in target_texts:
        if found_status[target]:
            continue
        matches = find_text(ocr_results, target, strict)
        if matches:
            found_status[target] = True
            center, (top_left, bottom_right) = matches[0]
            cv2.rectangle(annotated_frame, top_left, bottom_right, (0, 255, 0), 2)
            cv2.circle(annotated_frame, center, 5, (0, 0, 255), -1)
    return annotated_frame
