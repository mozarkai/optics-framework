"""Iframes for every web driver: the ``frame=`` step and where a frame shows on the page.

A driver adds only how it enters a frame and runs a script on an iframe element.
"""

import math
from dataclasses import dataclass
from typing import Any

from optics_framework.common import utils

# "frame=<iframe locator> >> <element locator>" looks inside that iframe only; steps nest.
FRAME_PREFIX = "frame="
FRAME_SEPARATOR = " >> "  # how a built loc spells it; a written one may leave out the spaces
# Where a frame's viewport starts in its parent's and the part of the iframe that shows there, or null when the
# iframe does not render. The iframe count and attributes are read in the same call, to tell later whether a parsed
# iframe node is this one.
FRAME_BOX_JS = """el => {
    const visible = (""" + utils.VISIBLE_RECTS_JS.strip() + """)([el], true)[0];
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (!r.width || !r.height || s.visibility === 'hidden' || s.display === 'none') return null;
    const iframes = Array.from(el.ownerDocument.querySelectorAll('iframe, frame'));
    // A CSS scale shows in the client rect but not in the layout size.
    const sx = r.width / (el.offsetWidth || r.width), sy = r.height / (el.offsetHeight || r.height);
    return {
        index: iframes.indexOf(el),
        count: iframes.length,
        x: r.x + (el.clientLeft + parseFloat(s.paddingLeft)) * sx,
        y: r.y + (el.clientTop + parseFloat(s.paddingTop)) * sy,
        sx,
        sy,
        visible,
        attrs: Object.fromEntries(['id', 'name', 'src', 'title'].map((a) => [a, el.getAttribute(a) || ''])),
    };
}"""

_EVERYWHERE = (-math.inf, -math.inf, math.inf, math.inf)
_NOWHERE = (0.0, 0.0, 0.0, 0.0)


def frame_step(element: str) -> tuple[str, str] | None:
    """``frame=<iframe> >> <rest>`` split into the iframe locator and the rest, or ``None`` for any other value.

    A ``>>`` inside quotes belongs to the iframe locator, such as ``css=iframe[title="Pay >> card"]``; a backslash
    escapes only inside quotes.
    """
    if element[: len(FRAME_PREFIX)].lower() != FRAME_PREFIX:
        return None
    rest = element[len(FRAME_PREFIX):]
    quote, escaped = None, False
    for i, ch in enumerate(rest):
        if escaped:
            escaped = False
        elif quote:
            escaped = ch == "\\"
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif rest.startswith(">>", i):
            return rest[:i].strip(), rest[i + 2:].strip()
    return None


def frame_steps(element: str) -> tuple[list[str], str]:
    """The iframe locators ``element``'s ``frame=`` steps name, outermost first, and the locator left after them."""
    frames = []
    while step := frame_step(element):
        frame, element = step
        frames.append(frame)
    return frames, element


@dataclass(frozen=True)
class FrameView:
    """Where a frame's viewport starts on the page, how much one of its CSS pixels spans there, and the region of the
    page it shows through once every iframe around it is clipped. A rotated or skewed iframe maps as unrotated."""

    x: float = 0.0
    y: float = 0.0
    scale: tuple[float, float] = (1.0, 1.0)
    clip: tuple[float, float, float, float] = _EVERYWHERE  # left, top, right, bottom

    def on_page(self, left: float, top: float, right: float, bottom: float) -> tuple[float, float, float, float]:
        sx, sy = self.scale
        return self.x + left * sx, self.y + top * sy, self.x + right * sx, self.y + bottom * sy

    def shows(self, part: list[float] | None) -> bool:
        """Whether ``part``, a ``[left, top, right, bottom]`` in the frame or null, meets the region it shows through."""
        if not part:
            return False
        left, top, right, bottom = self.on_page(*part)
        return max(left, self.clip[0]) < min(right, self.clip[2]) and max(top, self.clip[1]) < min(bottom, self.clip[3])

    def holds(self, x: float, y: float) -> bool:
        """Whether the page point ``x``, ``y`` lies in the region the frame shows through."""
        return self.clip[0] <= x <= self.clip[2] and self.clip[1] <= y <= self.clip[3]

    def child(self, box: dict) -> "FrameView":
        """The view of the frame inside an iframe of this one, from what ``FRAME_BOX_JS`` measured on that iframe."""
        seen = self.on_page(*box["visible"]) if box["visible"] else _NOWHERE
        clip = (*map(max, self.clip[:2], seen[:2]), *map(min, self.clip[2:], seen[2:]))
        x, y, _, _ = self.on_page(box["x"], box["y"], box["x"], box["y"])
        return FrameView(x, y, (self.scale[0] * box["sx"], self.scale[1] * box["sy"]), clip)

    def place(self, rect: dict[str, Any]) -> dict[str, Any]:
        """A ``{x, y, width, height, part}`` rect measured in the frame, moved onto the page and off screen unless its
        shown part meets where the frame shows. Placed before it is rounded, so a scaled frame's bounds stay within
        a pixel."""
        left, top, right, bottom = self.on_page(rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])
        placed = {"x": left, "y": top, "width": right - left, "height": bottom - top}
        return rect | placed | {"offscreen": not self.shows(rect.get("part"))}
