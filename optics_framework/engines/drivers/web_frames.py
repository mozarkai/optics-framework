"""What the Playwright and Selenium drivers share about iframes; imports neither, so each works without the other."""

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
            frame = rest[:i].strip()
            # Playwright reads "//" as XPath but not "(//iframe)[1]" or "/html/...".
            return ("xpath=" + frame if frame.startswith(("/", "(")) else frame), rest[i + 2:].strip()
    return None


_EVERYWHERE = (-math.inf, -math.inf, math.inf, math.inf)
_NOWHERE = (0.0, 0.0, 0.0, 0.0)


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

    def child(self, box: dict) -> "FrameView":
        """The view of the frame inside an iframe of this one, from what ``FRAME_BOX_JS`` measured on that iframe."""
        seen = self.on_page(*box["visible"]) if box["visible"] else _NOWHERE
        clip = (*map(max, self.clip[:2], seen[:2]), *map(min, self.clip[2:], seen[2:]))
        x, y, _, _ = self.on_page(box["x"], box["y"], box["x"], box["y"])
        return FrameView(x, y, (self.scale[0] * box["sx"], self.scale[1] * box["sy"]), clip)


@dataclass
class ShownFrame:
    """A child frame whose iframe renders, and where it shows on the page."""

    frame: Any
    parent: Any
    index: int  # among the parent document's iframe and frame elements, in document order
    count: int  # how many iframe and frame elements the parent document held at that moment
    attrs: dict  # its id, name, src and title, to tell whether a parsed iframe node is this one
    view: FrameView = FrameView()
