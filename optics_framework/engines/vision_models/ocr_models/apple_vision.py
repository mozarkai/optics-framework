import math

import cv2
import numpy as np
import objc
import Foundation
import Vision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TextInterface

RECOGNITION_LEVELS = {
    "accurate": Vision.VNRequestTextRecognitionLevelAccurate,
    "fast": Vision.VNRequestTextRecognitionLevelFast,
}
# Vision reads a frame at a reduced internal scale, so once the long side passes ~2048 px small UI text
# (13-15 px on a 1440p, ultrawide or 4K screen at 100 %) is dropped. Larger frames are also read in tiles.
# Tiles overlap by a line's width across and a line's height down, so most lines are whole in some tile;
# a line wider than the overlap still comes back from the whole-frame read.
WHOLE_FRAME_MAX = 2048
TILE_LONG, TILE_SHORT = 1920, 1200
OVERLAP_ALONG_LINES, OVERLAP_ACROSS_LINES = 640, 160
EDGE_PX = 3
SAME_LINE_COVER = 0.6
UNCOVERED_LINE_COVER = 0.3
MORE_LETTERS = 3


def _box(observation, width: int, height: int) -> list[tuple[int, int]]:
    # Vision measures from the bottom-left corner, in fractions of the frame.
    (x, y), (w, h) = observation.boundingBox()
    left, right = int(x * width), int((x + w) * width)
    top, bottom = int((1 - y - h) * height), int((1 - y) * height)
    return [(left, top), (right, top), (right, bottom), (left, bottom)]


def _spans(length: int, tile: int, overlap: int) -> list[tuple[int, int]]:
    if length <= tile:
        return [(0, length)]
    count = math.ceil((length - overlap) / (tile - overlap))
    size = math.ceil((length + (count - 1) * overlap) / count)
    step = (length - size) / (count - 1)
    return [(round(i * step), round(i * step) + size) for i in range(count)]


def _tiles(width: int, height: int) -> list[tuple[int, int, int, int]]:
    if width >= height:
        xs, ys = _spans(width, TILE_LONG, OVERLAP_ALONG_LINES), _spans(height, TILE_SHORT, OVERLAP_ACROSS_LINES)
    else:
        xs, ys = _spans(width, TILE_SHORT, OVERLAP_ALONG_LINES), _spans(height, TILE_LONG, OVERLAP_ACROSS_LINES)
    return [(x0, y0, x1, y1) for x0, x1 in xs for y0, y1 in ys]


def _at_inner_edge(box: tuple[int, int, int, int], tile: tuple[int, int, int, int], width: int, height: int) -> bool:
    """Whether a line read in ``tile`` touches an edge it shares with another tile, so it may be cut there.

    The tile beyond that edge holds the line whole, or, for a line wider than the overlap, the whole-frame read does.
    """
    left, top, right, bottom = box
    x0, y0, x1, y1 = tile
    return (x0 > 0 and left <= EDGE_PX) or (y0 > 0 and top <= EDGE_PX) \
        or (x1 < width and right >= x1 - x0 - EDGE_PX) or (y1 < height and bottom >= y1 - y0 - EDGE_PX)


def _cover(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    """Share of the smaller box that the two boxes have in common."""
    width = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return width * height / smaller if smaller else 0.0


def _covered_width(boxes: list) -> int:
    """How much of the x axis the boxes cover together, gaps left out."""
    covered, reach = 0, None
    for left, _, right, _ in sorted(boxes):
        start = left if reach is None else max(left, reach)
        covered += max(0, right - start)
        reach = right if reach is None else max(reach, right)
    return covered


def _letters(text: str) -> int:
    """Characters in ``text`` without spaces; a low-resolution read splits words, so words can't be counted."""
    return len("".join(text.split()))


def _with_whole_frame_line(kept: list, line: tuple) -> list:
    """``kept`` tile lines with one whole-frame line merged in.

    A line no tile line covers is added. One that tile lines cover only in part replaces them: it is clearly
    wider than they span together (a cut word left a piece short of the tile edge), or it reads clearly more
    letters (a word they missed). Otherwise both read the same line, and the whole-frame reading replaces the
    tile's only when Vision is more confident in it.
    """
    box, text, confidence = line
    covered = [other for other in kept if _cover(box, other[0]) >= UNCOVERED_LINE_COVER]
    if covered:
        wider = box[2] - box[0] > _covered_width([other[0] for other in covered]) + 2 * (box[3] - box[1])
        longer = _letters(text) >= sum(_letters(other[1]) for other in covered) + MORE_LETTERS
        if not wider and not longer and confidence <= max(other[2] for other in covered):
            return kept
    return [other for other in kept if all(other is not piece for piece in covered)] + [line]


class AppleVisionHelper(TextInterface):
    """OCR with the macOS Vision framework."""

    def __init__(self, config=None):
        """``capabilities.recognition_level`` is ``accurate`` (default) or ``fast``; ``capabilities.languages`` defaults to ``["en-US"]``."""
        caps = (config or {}).get("capabilities") or {}
        level = caps.get("recognition_level", "accurate")
        if level not in RECOGNITION_LEVELS:
            raise OpticsError(
                Code.E0501, message=f"apple_vision: recognition_level must be one of {sorted(RECOGNITION_LEVELS)}, got {level!r}."
            )
        self._level = RECOGNITION_LEVELS[level]
        self._languages = list(caps.get("languages") or ["en-US"])

    def _read(self, frame: np.ndarray) -> list:
        ok, encoded = cv2.imencode(".bmp", frame)
        if not ok:
            raise ValueError("apple_vision: the frame could not be encoded.")
        height, width = frame.shape[:2]
        with objc.autorelease_pool():
            data = Foundation.NSData.dataWithBytes_length_(encoded.tobytes(), len(encoded))
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(self._level)
            request.setRecognitionLanguages_(self._languages)
            request.setUsesLanguageCorrection_(True)
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
            done, error = handler.performRequests_error_([request], None)
            if not done:
                raise ValueError(f"apple_vision could not read the frame: {error}")
            results = []
            for observation in request.results() or []:
                candidate = observation.topCandidates_(1)[0]
                results.append((_box(observation, width, height), str(candidate.string()), float(candidate.confidence())))
        return results

    def _read_tiles(self, frame: np.ndarray) -> list[tuple[tuple[int, int, int, int], str, float]]:
        height, width = frame.shape[:2]
        lines = []
        for x0, y0, x1, y1 in _tiles(width, height):
            for corners, text, confidence in self._read(np.ascontiguousarray(frame[y0:y1, x0:x1])):
                (left, top), (right, bottom) = corners[0], corners[2]
                if not _at_inner_edge((left, top, right, bottom), (x0, y0, x1, y1), width, height):
                    lines.append(((left + x0, top + y0, right + x0, bottom + y0), text, confidence))
        kept: list[tuple[tuple[int, int, int, int], str, float]] = []
        for line in sorted(lines, key=lambda found: found[0][0] - found[0][2]):
            if all(_cover(line[0], other[0]) < SAME_LINE_COVER for other in kept):
                kept.append(line)
        return kept

    def detect_text(self, input_data: np.ndarray):
        height, width = input_data.shape[:2]
        if max(width, height) <= WHOLE_FRAME_MAX:
            results = self._read(input_data)
            return " ".join(text for _, text, _ in results), results
        kept = self._read_tiles(input_data)
        for corners, text, confidence in self._read(input_data):
            box = (corners[0][0], corners[0][1], corners[2][0], corners[2][1])
            kept = _with_whole_frame_line(kept, (box, text, confidence))
        kept.sort(key=lambda found: (found[0][1], found[0][0]))
        results = [([(left, top), (right, top), (right, bottom), (left, bottom)], text, confidence)
                   for (left, top, right, bottom), text, confidence in kept]
        return " ".join(text for _, text, _ in results), results
