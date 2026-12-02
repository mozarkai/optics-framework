"""Geometry that the drivers share for multi-finger gestures."""
from optics_framework.common.error import Code, OpticsError

Point = tuple[int, int]

# Fingers closer than this touch as one on most screens.
MIN_FINGER_GAP_PX = 20
_SPREAD = 0.9


def pinch_fingers(center: Point, area: dict, scale: float) -> tuple[tuple[Point, Point], tuple[Point, Point]]:
    """The start and end of each finger of a pinch about ``center``, side by side and inside ``area``.

    The fingers' distance changes by ``scale``: they move apart from near to far when ``scale`` is above 1
    and together from far to near when it is below 1. The far distance is as wide as ``area`` allows around
    ``center``, so a pinch on a map uses the whole map.
    """
    cx, cy = center
    far = int(min(cx - area["x"], area["x"] + area["width"] - cx) * _SPREAD)
    near = int(far / scale) if scale > 1 else int(far * scale)
    if 2 * near < MIN_FINGER_GAP_PX:
        raise OpticsError(
            Code.E0401,
            message=f"There is no room to pinch by {scale} at ({cx}, {cy}): the fingers would start or end "
                    f"{2 * near} px apart.",
            hint="Pinch a wider element, or use a scale closer to 1.",
        )
    start, end = (near, far) if scale > 1 else (far, near)
    return ((cx - start, cy), (cx - end, cy)), ((cx + start, cy), (cx + end, cy))
