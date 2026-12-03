"""The popup guard's view of the OCR rows on a BLE device."""
import json

from optics_framework.common import utils
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_screen import BlankScreen
from optics_framework.common.text_match import TextMatch, find_text

_DISMISS = frozenset({"dismiss", "close", "not now", "maybe later"})
_TEXT_LIMIT = 200


def _has_adjacent_text(rows: list[tuple], label: str, match: TextMatch) -> bool:
    (left, top), (right, bottom) = match.box
    for _, text, _ in rows:
        continuations = find_text(rows, f"{label} {text}", strict=True) + find_text(rows, f"{text} {label}", strict=True)
        for expanded in continuations:
            (x1, y1), (x2, y2) = expanded.box
            if expanded.box != match.box and x1 <= left and y1 <= top and right <= x2 and bottom <= y2:
                return True
    return False


def _whole_label(rows: list[tuple], label: str, match: TextMatch) -> bool:
    """Only complete detections form a dismiss control; 'close' inside a sentence is not one."""
    (left, top), (right, bottom) = match.box
    boxes = [box for box, _, _ in rows if left <= box[0][0] and top <= box[0][1]
             and box[2][0] <= right and box[2][1] <= bottom]
    extent = (
        (min(box[0][0] for box in boxes), min(box[0][1] for box in boxes)),
        (max(box[2][0] for box in boxes), max(box[2][1] for box in boxes)),
    ) if boxes else None
    return extent == match.box and not _has_adjacent_text(rows, label, match)


class OCRPopupScreen(BlankScreen):
    """One OCR read. None is unreadable; an empty list is a successful read with no text."""

    def __init__(self, rows: list[dict] | None, width: int, height: int, *, platform: str | None = None,
                 strict_element_match: bool = False):
        self.platform = platform
        self._strict_element_match = strict_element_match
        self.readable = rows is not None
        self.raw = json.dumps(rows, ensure_ascii=False) if rows is not None else ""
        self.missed = ""
        self._height = height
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

    def _banner(self) -> list[tuple]:
        # OCR alone cannot distinguish a title from a popup. Require a dismiss control,
        # several lines near the top, and a clear gap to *every* remaining body row.
        rows = [row for row in self._detections if row[0][0][1] >= 0.035 * self._height]
        banner = [row for row in rows if row[0][2][1] <= 0.22 * self._height]
        body = [row for row in rows if row not in banner]
        if not 2 <= len(banner) <= 4 or not body:
            return []
        if not any(_whole_label(banner, label, match) for label in _DISMISS
                   for match in find_text(banner, label, strict=True)):
            return []
        bottom = max(row[0][2][1] for row in banner)
        gap = min(row[0][0][1] for row in body) - bottom
        height = max(row[0][2][1] - row[0][0][1] for row in banner)
        tops = [row[0][0][1] for row in banner]
        if max(tops) - min(tops) < height / 2:
            return []
        return banner if gap >= max(0.08 * self._height, 3 * height) else []

    def has_dialog(self) -> bool:
        return self.readable and bool(self._banner())

    def popup_text(self) -> str:
        return " ".join(row[1] for row in self._banner() or self._detections)[:_TEXT_LIMIT]

    def popup_title(self) -> str:
        rows = self._banner() or self._detections
        return rows[0][1][:_TEXT_LIMIT] if rows else ""
