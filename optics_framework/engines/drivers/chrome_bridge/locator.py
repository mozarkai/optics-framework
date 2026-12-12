"""Optics web locator parser and element handle for the Chrome Bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from optics_framework.common import utils

_ALIASES = (
    ("loc=css:", "css="),
    ("loc=role:", "role="),
    ("testid=", "data-testid="),
    ("data-test=", "data-testid="),
    ("data-test-id=", "data-testid="),
)

_PREFIX_KINDS = (
    ("xpath=", "xpath"),
    ("css=", "css"),
    ("id=", "id"),
    ("data-testid=", "testid"),
    ("role=", "role"),
    ("loc=href:", "href"),
    ("text=", "text"),
    ("label=", "label"),
    ("placeholder=", "placeholder"),
    ("alt=", "alt"),
    ("title=", "title"),
)


@dataclass(frozen=True)
class ChromeElement:
    """Handle to an element located inside a live Chrome tab via the extension bridge."""

    ref: str
    frame_id: int
    selector: str
    xpath: str
    text: str
    rect: dict[str, int]
    visible: bool = True
    enabled: bool = True
    checked: bool = False
    tab_id: int | None = None

    def target_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "selector": self.selector, "xpath": self.xpath}

    def bbox(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        w = int(self.rect.get("width", 0))
        h = int(self.rect.get("height", 0))
        if w <= 0 or h <= 0:
            return None
        x = int(self.rect.get("x", 0))
        y = int(self.rect.get("y", 0))
        return ((x, y), (x + w, y + h))

    def is_enabled(self) -> bool:
        return self.enabled

    def is_selected(self) -> bool:
        return self.checked

    @classmethod
    def from_bridge(cls, raw: dict[str, Any], tab_id: int | None = None) -> "ChromeElement":
        return cls(
            tab_id=tab_id,
            ref=str(raw.get("ref") or ""),
            frame_id=int(raw.get("frameId") or 0),
            selector=str(raw.get("selector") or ""),
            xpath=str(raw.get("xpath") or ""),
            text=str(raw.get("text") or ""),
            rect=dict(raw.get("rect") or {}),
            visible=bool(raw.get("visible", True)),
            enabled=bool(raw.get("enabled", True)),
            checked=bool(raw.get("checked", False)),
        )


def _unquoted(value: str) -> tuple[str, bool]:
    inner = utils.unquote(value)
    return (value, False) if inner is None else (inner, True)


_QUOTABLE_KINDS = frozenset({"text", "label", "placeholder", "alt", "title"})


def _normalize_alias(raw: str) -> str:
    for alias, canonical in _ALIASES:
        rest = utils.strip_prefix(raw, alias)
        if rest is not None:
            return canonical + rest
    return raw


def _match_explicit_prefix(raw: str, *, exact: bool, visible_only: bool) -> dict[str, Any] | None:
    for prefix, kind in _PREFIX_KINDS:
        rest = utils.strip_prefix(raw, prefix)
        if rest is None:
            continue
        if kind in _QUOTABLE_KINDS:
            value, quoted = _unquoted(rest)
            return {"kind": kind, "value": value, "exact": exact or quoted, "visibleOnly": visible_only}
        return {"kind": kind, "value": rest, "exact": exact, "visibleOnly": visible_only}
    return None


def parse_locator(element: str, *, exact: bool = False, visible_only: bool = False) -> dict[str, Any]:
    """Translate an Optics locator string into a ``page.locate`` query dict; ``frame=`` steps become its ``frames``."""
    frames = []
    while step := utils.frame_step(element.strip()):
        frame, element = step
        frames.append(_parse_one(frame, exact=exact, visible_only=False))
    query = _parse_one(element, exact=exact, visible_only=visible_only)
    return query | {"frames": frames} if frames else query


def _parse_one(element: str, *, exact: bool, visible_only: bool) -> dict[str, Any]:
    raw = _normalize_alias(element.strip())
    explicit = _match_explicit_prefix(raw, exact=exact, visible_only=visible_only)
    if explicit is not None:
        return explicit
    el_type = utils.determine_element_type(raw)
    if el_type == "XPath":
        return {"kind": "xpath", "value": raw, "exact": exact, "visibleOnly": visible_only}
    if el_type == "CSS":
        # A value such as "#Trending" or "p.m." looks like CSS and is often the text on the screen.
        return {"kind": "css", "value": raw, "orText": True, "exact": exact, "visibleOnly": visible_only}
    value, quoted = _unquoted(raw)
    return {"kind": "auto", "value": value, "exact": exact or quoted, "visibleOnly": visible_only}
