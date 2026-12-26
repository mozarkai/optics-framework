"""The popup guard's view of the OCR rows on a BLE device."""
import json

from optics_framework.common import utils
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_screen import BlankScreen, WayOut, taps, way
from optics_framework.common.text_match import find_text

_TEXT_LIMIT = 200


class OCRPopupScreen(BlankScreen):
    """One OCR read. None is unreadable; an empty list is a successful read with no text. Text alone does not say what is a popup."""

    def __init__(self, rows: list[dict] | None, width: int, height: int, *, platform: str | None = None,
                 strict_element_match: bool = False):
        self.platform = platform
        self._strict_element_match = strict_element_match
        self.readable = rows is not None
        self.raw = json.dumps(rows, ensure_ascii=False) if rows is not None else ""
        self.missed = ""
        self._detections = []
        for row in rows or []:
            bounds, text = row.get("bounds", {}), row.get("text", "")
            if not text.strip() or not all(key in bounds for key in ("x1", "y1", "x2", "y2")):
                continue
            x1, y1, x2, y2 = (bounds[key] for key in ("x1", "y1", "x2", "y2"))
            if 0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height:
                self._detections.append(([(x1, y1), (x2, y1), (x2, y2), (x1, y2)], text, None))
            else:
                internal_logger.debug(
                    "BLE popup OCR bounds %s outside a usable box in frame %sx%s; popup read is unreadable",
                    (x1, y1, x2, y2), width, height,
                )
                self.readable = False
        self._detections.sort(key=lambda row: (row[0][0][1], row[0][0][0]))
        self.readable = self.readable and (not rows or bool(self._detections))

    def matches(self, detect: PopupDetect) -> list[str] | None:
        self.missed = ""
        if not self.readable:
            return None
        for key, value in detect.model_dump().items():
            if value and key != "text_contains":
                self.missed = key
                return None
        found = []
        if detect.text_contains:
            if not any(find_text(self._detections, text) for text in detect.text_contains):
                self.missed = "text_contains"
                return None
            found.append("text_contains")
        return found or None

    def point_of(self, target: str) -> tuple[int, int] | None:
        text, text_only = utils.parse_text_only_prefix(target)
        if not text_only and utils.determine_element_type(text) != "Text":
            return None
        matches = find_text(self._detections, utils.without_prefix(text, "text="), strict=self._strict_element_match)
        return matches[0].center if matches else None

    def popup_text(self) -> str:
        return " ".join(self.texts())[:_TEXT_LIMIT]

    def popup_title(self) -> str:
        return next(iter(self.texts()), "")[:_TEXT_LIMIT]

    def texts(self) -> list[str]:
        return [" ".join(text.split()) for _, text, _ in self._detections] if self.readable else []

    def ways_out(self) -> list[WayOut]:
        return [*taps((text, text) for text in self.texts()), way("back")]
