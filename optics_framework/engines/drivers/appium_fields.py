"""Find the text field a caption names in an Appium page source, as Playwright does on the web."""
import re
from typing import Any, Optional
from optics_framework.engines.drivers.appium_UI_helper import FIELD_NAME_ATTRS, INPUT_CLASS_FRAGMENTS

_CAPTION_ATTRS = ("text", "content-desc", "label", "name", "value")


def is_field(class_name: str) -> bool:
    return any(fragment in class_name for fragment in INPUT_CLASS_FRAGMENTS)


def _tag(node: Any) -> str:
    return node.get("class") or (node.tag if isinstance(node.tag, str) else "")


def _bounds(node: Any) -> Optional[tuple[int, int, int, int]]:
    if node.get("bounds"):
        numbers = [int(n) for n in re.findall(r"-?\d+", node.get("bounds"))]
        return tuple(numbers) if len(numbers) == 4 else None
    try:
        x, y = int(float(node.get("x"))), int(float(node.get("y")))
        return x, y, x + int(float(node.get("width"))), y + int(float(node.get("height")))
    except (TypeError, ValueError):
        return None


def node_at(root: Any, rect: dict, text: str) -> Optional[Any]:
    """The node drawn at ``rect`` (a WebElement rect), preferring the one that shows ``text``."""
    want = (rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])
    same = [
        node for node in root.iter()
        if (b := _bounds(node)) and all(abs(a - w) <= 1 for a, w in zip(b, want))
    ]
    shows_text = [node for node in same if text and any(node.get(a) == text for a in _CAPTION_ATTRS)]
    return (shows_text or same or [None])[-1]


def _names(field: Any, text: str, exact: bool) -> bool:
    values = [(field.get(a) or "").strip().lower() for a in FIELD_NAME_ATTRS]
    return any(v == text if exact else text in v for v in values)


def field_for(root: Any, caption: Any) -> Optional[Any]:
    """The field ``caption`` names, or ``None`` when no single field fits."""
    fields = [node for node in root.iter() if is_field(_tag(node))]
    text = next((caption.get(a).strip() for a in _CAPTION_ATTRS if (caption.get(a) or "").strip()), "").lower()
    for exact in (True, False) if text else ():
        named = [f for f in fields if _names(f, text, exact)]
        if len(named) == 1:
            return named[0]
    for container in caption.iterancestors():
        inside = [node for node in container.iter() if is_field(_tag(node))]
        if inside:
            return inside[0] if len(inside) == 1 else _laid_out_with(caption, inside)
    return None


def _laid_out_with(caption: Any, fields: list) -> Optional[Any]:
    """The field on the caption's row to its right, else the nearest one under it, as forms lay a label and its field out."""
    box = _bounds(caption)
    if box is None:
        return None
    placed = [(field, b) for field in fields if (b := _bounds(field))]
    nearest = _nearest(placed, box, _gap_beside) or _nearest(placed, box, _gap_under)
    return nearest[0] if len(nearest) == 1 else None


def _gap_beside(caption: tuple, field: tuple) -> Optional[int]:
    _, top, right, bottom = caption
    return field[0] - right if field[1] < bottom and top < field[3] and field[0] >= right - 1 else None


def _gap_under(caption: tuple, field: tuple) -> Optional[int]:
    left, _, right, bottom = caption
    return field[1] - bottom if field[1] >= bottom - 1 and field[0] < right and left < field[2] else None


def _nearest(placed: list, caption: tuple, gap: Any) -> list:
    """The fields closest to the caption by ``gap``, several when they are as close."""
    found = [(g, field) for field, b in placed if (g := gap(caption, b)) is not None]
    best = min((g for g, _ in found), default=None)
    return [field for g, field in found if g == best]


def absolute_xpath(node: Any) -> str:
    parts = []
    while node.getparent() is not None:
        parent = node.getparent()
        same_tag = [child for child in parent if child.tag == node.tag]
        parts.append(f"{node.tag}[{same_tag.index(node) + 1}]")
        node = parent
    parts.append(node.tag)
    return "/" + "/".join(reversed(parts))
