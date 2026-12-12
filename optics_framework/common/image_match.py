"""Select a template copy from scored detections across image engines."""

from dataclasses import dataclass
from typing import Literal

MatchResult = tuple[Literal[True], tuple[int, int], tuple[tuple[int, int], tuple[int, int]]]
_COPY_MARGIN = 0.03


@dataclass(frozen=True)
class ImageHit:
    x: int
    y: int
    w: int
    h: int
    score: float

    def as_result(self) -> MatchResult:
        center = self.x + self.w // 2, self.y + self.h // 2
        return True, center, ((self.x, self.y), (self.x + self.w, self.y + self.h))


def select_copy(hits: list[ImageHit], index: int | None) -> ImageHit | None:
    """Pick the strongest hit, or the zero-based copy in reading order."""
    if not hits:
        return None
    # Break score ties in reading order, independent of the detector's output order.
    best = min(hits, key=lambda hit: (-hit.score, hit.y, hit.x))
    if index is None:
        return best

    # A noisier best match widens the copy margin by its own shortfall.
    minimum = best.score - _COPY_MARGIN - (1 - best.score)
    copies = [hit for hit in hits if hit.score >= minimum]
    if not 0 <= index < len(copies):
        return None
    copies.sort(key=lambda hit: (hit.y, hit.x))
    return copies[index]
