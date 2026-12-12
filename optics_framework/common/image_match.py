"""One ``index`` rule for every image engine: an engine finds scored hits, ``pick_copy`` picks one."""
from dataclasses import dataclass

# How far under the best hit a copy may score on a clean frame; a noisier best widens it by its own shortfall.
COPY_MARGIN = 0.03


@dataclass(frozen=True)
class ImageHit:
    x: int
    y: int
    w: int
    h: int
    score: float

    @property
    def match(self) -> tuple[bool, tuple[int, int], tuple[tuple[int, int], tuple[int, int]]]:
        """``find_element``'s result: success, centre, (top left, bottom right)."""
        return True, (self.x + self.w // 2, self.y + self.h // 2), ((self.x, self.y), (self.x + self.w, self.y + self.h))


class IndexMiss:
    """Distinct matches exist but ``index`` selects none: definitive not-found.

    Callers must not fall back to SIFT, which has no ``index`` notion and
    would return its single best match -- a false positive.
    """

    __slots__ = ()


INDEX_MISS = IndexMiss()


def pick_copy(hits: list[ImageHit], index: int | None) -> ImageHit | IndexMiss | None:
    """The strongest hit, or the ``index``-th copy of it in reading order."""
    if not hits:
        return None
    best = max(hits, key=lambda h: h.score)
    if index is None:
        return best
    # A look-alike (a list row or button with another label) clears the bar too; index counts copies only.
    hits = [h for h in hits if h.score >= best.score - COPY_MARGIN - (1 - best.score)]
    # hits[-1] would otherwise wrap silently to the last match.
    if index < 0 or index >= len(hits):
        return INDEX_MISS
    return sorted(hits, key=lambda h: (h.y, h.x))[index]
