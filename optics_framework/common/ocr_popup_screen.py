from collections.abc import Sequence
from typing import Optional

from optics_framework.common import utils
from optics_framework.common.models import PopupDetect
from optics_framework.common.text_match import find_text

TEXT_LIMIT = 200
_TOP_BANNER_HEIGHT = 0.24
_MIN_BANNER_GAP = 0.10


class OCRPopupScreen:
    alerts_outside_source = False
    app_id = None

    def __init__(self, rows: Optional[list[dict]], platform: str, height: int):
        self._readable = rows is not None
        self.platform = platform
        self._height = height
        self.missed = ""
        self._detections = self._make_detections(rows or [])
        self._text = " ".join(text for _, text, _ in self._detections)

    @property
    def raw(self) -> str:
        return self._text

    @property
    def readable(self) -> bool:
        return self._readable

    def add_alert(self, _text: str, _buttons: Sequence[str]) -> None:
        return None

    def matches(self, detect: PopupDetect) -> Optional[list[str]]:
        self.missed = ""
        found = []
        if detect.text_contains:
            if not any(find_text(self._detections, text) for text in detect.text_contains):
                self.missed = "text_contains"
                return None
            found.append("text_contains")
        if detect.resource_id:
            self.missed = "resource_id"
            return None
        if detect.xpath:
            self.missed = "xpath"
            return None
        return found

    def has_dialog(self) -> bool:
        if not self.readable or self._height <= 0:
            return False
        top = [
            bbox for bbox, _, _ in self._detections
            if bbox[0][1] < self._height * _TOP_BANNER_HEIGHT
            and bbox[1][1] < self._height * _TOP_BANNER_HEIGHT
        ]
        body_tops = [
            bbox[0][1] for bbox, _, _ in self._detections
            if bbox[0][1] >= self._height * (_TOP_BANNER_HEIGHT + _MIN_BANNER_GAP)
        ]
        if len(top) < 2 or not body_tops:
            return False
        banner_bottom = max(bbox[1][1] for bbox in top)
        return min(body_tops) - banner_bottom >= self._height * _MIN_BANNER_GAP

    def kind(self) -> str:
        return "in_app"

    def popup_text(self) -> str:
        return self._text[:TEXT_LIMIT]

    def popup_title(self) -> str:
        return next((text for _, text, _ in self._detections), "")[:TEXT_LIMIT]

    def point_of(self, target: str) -> Optional[tuple[int, int]]:
        if utils.determine_element_type(target) != "Text":
            return None
        text = utils.parse_text_only_prefix(target)[0].removeprefix("text=")
        matches = find_text(self._detections, text)
        return matches[0].center if matches else None

    @staticmethod
    def _make_detections(rows: list[dict]) -> list[tuple]:
        detections = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            text = row.get("text", "")
            bounds = row.get("bounds")
            if not isinstance(text, str) or not text.strip() or not isinstance(bounds, dict):
                continue
            coordinates = tuple(bounds.get(key) for key in ("x1", "y1", "x2", "y2"))
            if not all(isinstance(value, (int, float)) for value in coordinates):
                continue
            x1, y1, x2, y2 = coordinates
            if x2 <= x1 or y2 <= y1:
                continue
            detections.append(([(x1, y1), (x2, y2)], text, None))
        return detections
