"""OCR-backed PopupScreen for BLE sessions."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any, List, Optional, Tuple

from optics_framework.common import utils
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_screen import PopupScreen
from optics_framework.common.text_match import find_text

TEXT_LIMIT = 200
_STATUS_BAR = 0.05
_BANNER_BAND = 0.28
_BANNER_GAP_RATIO = 1.0

_DISMISS_LABELS = frozenset({
    "allow",
    "cancel",
    "clear",
    "close",
    "deny",
    "dismiss",
    "don't allow",
    "dont allow",
    "got it",
    "ignore",
    "later",
    "mark as read",
    "maybe later",
    "no thanks",
    "not now",
    "ok",
    "reply",
    "skip",
})


@dataclass(frozen=True)
class _Row:
    text: str
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def center_y(self) -> float:
        return (self.y1 + self.y2) / 2.0

    @property
    def height(self) -> int:
        return self.y2 - self.y1

    def to_detection(self) -> tuple[tuple[tuple[int, int], ...], str]:
        box = ((self.x1, self.y1), (self.x2, self.y1), (self.x2, self.y2), (self.x1, self.y2))
        return box, self.text


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return round(value)


def _parse_row(item: Any) -> Optional[_Row]:
    if not isinstance(item, Mapping):
        return None
    text = item.get("text")
    bounds = item.get("bounds")
    if not isinstance(text, str) or not text.strip() or not isinstance(bounds, Mapping):
        return None
    coords = tuple(_as_int(bounds.get(k)) for k in ("x1", "y1", "x2", "y2"))
    if any(c is None for c in coords):
        return None
    x1, y1, x2, y2 = coords  # type: ignore[misc]
    if x2 <= x1 or y2 <= y1:
        return None
    return _Row(" ".join(text.split()), x1, y1, x2, y2)


def _same_line(a: _Row, b: _Row) -> bool:
    short, tall = (a, b) if a.height <= b.height else (b, a)
    return tall.y1 <= short.center_y <= tall.y2


def _group_lines(rows: Sequence[_Row]) -> list[list[_Row]]:
    lines: list[list[_Row]] = []
    for row in sorted(rows, key=lambda r: (r.center_y, r.x1)):
        if lines and _same_line(row, lines[-1][0]):
            lines[-1].append(row)
        else:
            lines.append([row])
    for line in lines:
        line.sort(key=lambda r: r.x1)
    return lines


def _control_runs(line: Sequence[_Row]) -> list[list[_Row]]:
    """Group horizontally adjacent boxes on one line into controls; wider gaps separate distinct controls."""
    runs: list[list[_Row]] = []
    for row in line:
        if runs and row.x1 - runs[-1][-1].x2 <= max(row.height, runs[-1][-1].height):
            runs[-1].append(row)
        else:
            runs.append([row])
    return runs


def _normalize_label(text: str) -> str:
    return " ".join(text.split()).casefold().replace("\u2019", "'")


def _is_dismiss_run(run: Sequence[_Row]) -> bool:
    """True when the run is one dismiss label or adjacent dismiss labels with no surrounding prose."""
    texts = [_normalize_label(r.text) for r in run]
    n = len(texts)
    reachable = [False] * (n + 1)
    reachable[0] = True
    for i in range(n):
        if not reachable[i]:
            continue
        for j in range(i + 1, n + 1):
            if " ".join(texts[i:j]) in _DISMISS_LABELS:
                reachable[j] = True
    return reachable[n]


def _has_dismiss_label(lines: Sequence[Sequence[_Row]]) -> bool:
    return any(_is_dismiss_run(run) for line in lines for run in _control_runs(line))


def _top_component(lines: Sequence[list[_Row]]) -> tuple[list[list[_Row]], list[list[_Row]]]:
    """Split off the topmost contiguous vertical group of lines from content separated below it."""
    component = [lines[0]]
    comp_rows = list(lines[0])
    comp_bottom = max(r.y2 for r in lines[0])
    for idx in range(1, len(lines)):
        next_top = min(r.y1 for r in lines[idx])
        avg_height = sum(r.height for r in comp_rows) / len(comp_rows)
        if next_top - comp_bottom >= avg_height * _BANNER_GAP_RATIO:
            return component, list(lines[idx:])
        component.append(lines[idx])
        comp_rows.extend(lines[idx])
        comp_bottom = max(comp_bottom, max(r.y2 for r in lines[idx]))
    return component, []


class BLEScreen(PopupScreen):
    """An OCR screen snapshot for BLE sessions, implementing PopupScreen."""

    def __init__(
        self,
        rows: Optional[Sequence[Any]],
        platform: Optional[str] = None,
        frame: Optional[Tuple[int, int]] = None,
    ) -> None:
        self._platform = platform
        self._frame = frame if frame and frame[0] > 0 and frame[1] > 0 else None
        self._missed = ""
        if rows is None or not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            self._rows: list[_Row] = []
            self._readable = False
        else:
            parsed = [row for item in rows if (row := _parse_row(item)) is not None]
            self._rows = parsed
            self._readable = len(rows) == 0 or bool(parsed)
        self._detections = [row.to_detection() for row in self._rows]
        self._banner: Optional[list[_Row]] = None

    @property
    def raw(self) -> str:
        return "\n".join(row.text for row in self._rows)

    @property
    def missed(self) -> str:
        return self._missed

    @property
    def readable(self) -> bool:
        return self._readable

    @property
    def platform(self) -> Optional[str]:
        return self._platform

    @property
    def app_id(self) -> Optional[str]:
        return None

    @property
    def alerts_outside_source(self) -> bool:
        return False

    def add_alert(self, text: str, buttons: Sequence[str]) -> None:  # NOSONAR BLE has no native alert API
        return None

    def matches(self, detect: PopupDetect) -> Optional[List[str]]:
        """Match detect criteria against OCR rows; resource_id and xpath never match on OCR."""
        found: List[str] = []
        self._missed = ""
        if not self._readable:
            if detect.text_contains:
                self._missed = "text_contains"
            elif detect.resource_id:
                self._missed = "resource_id"
            else:
                self._missed = "xpath"
            return None
        if detect.text_contains:
            if not any(find_text(self._detections, needle) for needle in detect.text_contains):
                self._missed = "text_contains"
                return None
            found.append("text_contains")
        if detect.resource_id:
            self._missed = "resource_id"
            return None
        if detect.xpath:
            self._missed = "xpath"
            return None
        return found

    def _banner_rows(self) -> list[_Row]:
        if self._banner is not None:
            return self._banner
        self._banner = self._detect_banner()
        return self._banner

    def _detect_banner(self) -> list[_Row]:
        if not self._readable or self._frame is None or len(self._rows) < 2:
            return []
        height = self._frame[1]
        status_limit = _STATUS_BAR * height
        banner_limit = _BANNER_BAND * height
        content_rows = [r for r in self._rows if r.center_y >= status_limit]
        if len(content_rows) < 2:
            return []
        banner_lines, _ = _top_component(_group_lines(content_rows))
        if len(banner_lines) < 2:
            return []
        banner_rows = [row for line in banner_lines for row in line]
        if any(row.center_y > banner_limit for row in banner_rows):
            return []
        if not _has_dismiss_label(banner_lines):
            return []
        return banner_rows

    def has_dialog(self) -> bool:
        return bool(self._banner_rows())

    def kind(self) -> str:
        return "system_alert" if self.has_dialog() else "in_app"

    def popup_text(self) -> str:
        source = self._banner_rows() or self._rows
        return " ".join(row.text for row in source)[:TEXT_LIMIT]

    def popup_title(self) -> str:
        source = self._banner_rows() or self._rows
        return source[0].text[:TEXT_LIMIT] if source else ""

    def point_of(self, target: str) -> Optional[Tuple[int, int]]:
        """Center (x, y) of the best OCR match for a text target, or None for non-text targets and misses."""
        if not self._detections or not isinstance(target, str) or not target.strip():
            return None
        if utils.determine_element_type(target) != "Text":
            return None
        text = utils.parse_text_only_prefix(target)[0]
        query = utils.without_prefix(text, "text=")
        matches = find_text(self._detections, query)
        return matches[0].center if matches else None
