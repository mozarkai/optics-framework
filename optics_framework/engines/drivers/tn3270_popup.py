"""TN3270 screen adapter for the Optics popup guard."""

from __future__ import annotations

from typing import Any, List, Optional, Sequence, Tuple

from lxml import etree  # type: ignore[import-untyped]

from optics_framework.common import utils
from optics_framework.common.error import OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_screen import WayOut, way

TEXT_LIMIT = 200
# VM shows the terminal's state in the last columns of the bottom row; these two wait for a key.
_VM_STATUS_COLUMNS = 20
_VM_WAITING = ("MORE...", "HOLDING")


def _parse_bounds_centre(raw_bounds: str) -> Optional[Tuple[int, int]]:
    if not raw_bounds.startswith("[") or "][" not in raw_bounds or not raw_bounds.endswith("]"):
        return None
    left, right = raw_bounds[1:-1].split("][", 1)
    parts = [*left.split(","), *right.split(",")]
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return None
    x1, y1, x2, y2 = map(int, parts)
    return ((x1 + x2) // 2, (y1 + y2) // 2) if x2 > x1 and y2 > y1 else None


class Tn3270PopupScreen:
    """One read of a rendered TN3270 XML ``<screen>`` for ``PopupGuard``."""

    def __init__(self, raw: Optional[str]) -> None:
        self.raw = raw or ""
        self.root: Optional[etree._Element] = None
        if raw:
            try:
                self.root = etree.fromstring(raw.encode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - unreadable XML behaves as non-matching screen
                internal_logger.debug("TN3270 popup guard: invalid XML source: %s", exc)
        self.lines: List[str] = (
            [n.get("text") or "" for n in self.root.findall(".//lines/line")]
            if self.root is not None
            else []
        )
        self.missed = ""

    @property
    def readable(self) -> bool:
        return self.root is not None

    @property
    def platform(self) -> Optional[str]:
        return "mainframe" if self.root is not None else None

    @property
    def app_id(self) -> Optional[str]:
        if self.root is None:
            return None
        return self.root.get("lu") or self.root.get("lu_name") or self.root.get("model") or None

    @property
    def alerts_outside_source(self) -> bool:
        return False

    def add_alert(self, text: str, buttons: Sequence[str]) -> None:  # NOSONAR TN3270 has no out-of-band OS alert
        return None

    def _non_empty_lines(self) -> List[str]:
        return [line.strip() for line in self.lines if line.strip()]

    def has_dialog(self) -> bool:
        """Whether the terminal itself waits for a key: TSO's ``***``, or VM's status area. A rule or a decision model names any other prompt."""
        return any(line.endswith("***") for line in self._non_empty_lines()[-2:]) or self._vm_waits()

    def _vm_waits(self) -> bool:
        if self.root is None:
            return False
        rows, cols = (int(self.root.get(size) or default) for size, default in (("rows", 24), ("cols", 80)))
        bottom = next((line.get("text") or "" for line in self.root.findall(".//lines/line") if line.get("row") == str(rows)), "")
        return bottom[cols - _VM_STATUS_COLUMNS:].strip().startswith(_VM_WAITING)

    def kind(self) -> str:
        return "in_app"

    def popup_text(self) -> str:
        return " ".join(self._non_empty_lines())[:TEXT_LIMIT]

    def popup_title(self) -> str:
        non_empty = self._non_empty_lines()
        return non_empty[0][:TEXT_LIMIT] if non_empty else ""

    def _matches_xpath(self, xpath_expr: str) -> bool:
        if self.root is None:
            return False
        try:
            return bool(self.root.xpath(xpath_expr))
        except etree.XPathError as exc:
            internal_logger.debug("TN3270 popup guard: invalid xpath %r: %s", xpath_expr, exc)
            return False

    def _matches_resource_id(self, resource_id: str) -> bool:
        if self.root is None:
            return False
        return any(node.get("id") == resource_id for node in self.root.iter() if isinstance(node.tag, str))

    def _matches_text(self, terms: List[str]) -> bool:
        lowered = "\n".join(self.lines).lower()
        return any(term.lower() in lowered for term in terms)

    def matches(self, detect: PopupDetect) -> Optional[List[str]]:
        found: List[str] = []
        self.missed = ""
        checks: tuple[tuple[str, Any, Any], ...] = (
            ("text_contains", detect.text_contains, self._matches_text),
            ("resource_id", detect.resource_id, self._matches_resource_id),
            ("xpath", detect.xpath, self._matches_xpath),
        )
        for name, value, predicate in checks:
            if not value:
                continue
            if not predicate(value):
                self.missed = name
                return None
            found.append(name)
        return found

    def chained_page_id(self) -> Optional[str]:
        """Untruncated screen lines so chained >200-char 3270 prompts advance when screen content changes."""
        if not self.readable:
            return None
        lines = [line.rstrip() for line in self.lines]
        return "\n".join(lines) if any(lines) else None

    def texts(self) -> List[str]:
        return self._non_empty_lines()

    def ways_out(self) -> List[WayOut]:
        return [way("key", "ENTER"), way("key", "CLEAR"), way("back")]

    def point_of(self, target: str) -> Optional[Tuple[int, int]]:
        if self.root is None or target.strip().lower().startswith("key="):
            # A key target is pressed through the key path, never tapped as a same-named field.
            return None
        nodes = [node for node in self._nodes_of(target) if node.tag != "key"]
        return next((pt for node in nodes if (pt := _parse_bounds_centre(node.get("bounds") or ""))), None)

    def _xpath_nodes(self, target: str) -> List[Any]:
        if self.root is None:
            return []
        try:
            resolved = utils.resolve_locator(target).strip()
            if resolved.lower().startswith(utils.XPATH_PREFIX):
                resolved = resolved[len(utils.XPATH_PREFIX) :].lstrip()
            found = self.root.xpath(resolved)
        except (etree.XPathError, OpticsError):
            return []
        return [n for n in found if isinstance(n, etree._Element)] if isinstance(found, list) else []

    @staticmethod
    def _node_matches_text(node: etree._Element, wanted: str) -> bool:
        if node.tag not in ("field", "key"):
            return False
        return any((node.get(attr) or "").strip().casefold() == wanted for attr in ("id", "label", "text", "aid"))

    def _nodes_of(self, target: str) -> List[Any]:
        if self.root is None:
            return []
        if utils.determine_element_type(target) == "XPath":
            return self._xpath_nodes(target)
        low = target.strip().lower()
        stripped = target.split("=", 1)[1] if low.startswith(("text=", "field=", "label=")) else target
        wanted = stripped.strip().casefold()
        return [node for node in self.root.iter() if self._node_matches_text(node, wanted)]
