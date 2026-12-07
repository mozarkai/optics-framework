"""Where an Android browser draws its page, read from the browser's own views in an Appium page source."""
import re
from typing import Any, Optional

# Screen pixels that a fractional CSS viewport size adds when it is rounded.
_ROUNDING_PX = 2
_SCALE_TOLERANCE = 0.02


def _rect(node: Any) -> dict[str, int]:
    left, top, right, bottom = (int(number) for number in re.findall(r"-?\d+", node.get("bounds")))
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def page_area(root: Any, packages: tuple[str, ...]) -> Optional[dict[str, int]]:
    """Screen area that starts where a browser of ``packages`` draws the top of its page, if one is shown."""
    for package in packages:
        holders = root.xpath(f"//*[@resource-id='{package}:id/compositor_view_holder']")
        if len(holders) != 1:
            continue
        area = _rect(holders[0])
        for toolbar in root.xpath(f"//*[@resource-id='{package}:id/toolbar']"):
            bar = _rect(toolbar)
            covered = bar["y"] + bar["height"] - area["y"]
            # A toolbar at the bottom of the window does not move the page down, and a hidden one is not listed.
            if 0 < covered < area["height"] / 2:
                return {**area, "y": area["y"] + covered, "height": area["height"] - covered}
        return area
    return None


def viewport_in(area: dict[str, int], width: float, height: float, pixel_ratio: float) -> Optional[dict[str, int]]:
    """Screen rect of a visual viewport of ``width`` x ``height`` CSS pixels at the top of ``area``.

    None when the page's own pixel ratio or height does not fit the area, so no tap is placed by a guess.
    """
    if width <= 0:
        return None
    factor = area["width"] / width
    if abs(factor - pixel_ratio) > _SCALE_TOLERANCE * pixel_ratio or height * factor > area["height"] + _ROUNDING_PX:
        return None
    return {**area, "height": min(round(height * factor), area["height"])}
