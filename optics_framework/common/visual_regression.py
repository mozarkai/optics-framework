"""Deterministic comparison of approved and current screenshots (no network or model calls)."""
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from skimage.metrics import structural_similarity

from optics_framework.common.image_decode import MAX_ENCODED_BYTES, decode_image, image_size

# Bound the working set of the floating-point SSIM map, not just decoded image size.
MAX_VISUAL_PIXELS = 8_400_000
_SSIM_TILE = 512
_SSIM_RADIUS = 3


@dataclass(frozen=True)
class VisualResult:
    passed: bool
    similarity: float | None
    changed_fraction: float | None
    baseline_size: tuple[int, int]
    actual_size: tuple[int, int]
    reason: str


def read_visual_image(path: Path) -> np.ndarray:
    with path.open("rb") as handle:
        data = handle.read(MAX_ENCODED_BYTES + 1)
    if not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8")):
        raise ValueError("Visual comparisons require a PNG or JPEG image.")
    width, height = image_size(data)
    _check_size(width, height)
    return decode_image(data, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)


def _check_size(width: int, height: int) -> None:
    if min(width, height) < 7 or width * height > MAX_VISUAL_PIXELS:
        raise ValueError("Visual images must be at least 7x7 and at most 8.4 million pixels.")


def _frame_size(frame: np.ndarray) -> tuple[int, int]:
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError("Expected an 8-bit, three-channel BGR screenshot.")
    height, width = frame.shape[:2]
    _check_size(width, height)
    return width, height


def _fraction(value: str | float, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number between 0 and 1.") from exc
    if not 0 <= number <= 1:
        raise ValueError(f"{name} must be a number between 0 and 1.")
    return number


def _tolerance(value: str | int) -> int:
    try:
        number = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("pixel_tolerance must be an integer from 0 to 255.") from exc
    if not 0 <= number <= 255:
        raise ValueError("pixel_tolerance must be an integer from 0 to 255.")
    return number


def _included_pixels(width: int, height: int, regions: str) -> np.ndarray:
    included = np.ones((height, width), dtype=bool)
    for region in regions.split(";") if regions else ():
        try:
            x, y, w, h = (int(value) for value in region.split(":"))
        except ValueError as exc:
            raise ValueError("Ignore regions use x:y:width:height, separated by semicolons.") from exc
        if min(x, y) < 0 or min(w, h) <= 0 or x + w > width or y + h > height:
            raise ValueError("Ignore region lies outside the image or has no area.")
        included[y:y + h, x:x + w] = False
    if not included.any():
        raise ValueError("Ignore regions cannot cover the entire image.")
    return included


def _structural_score(expected: np.ndarray, observed: np.ndarray, included: np.ndarray) -> float:
    """Mean SSIM over included pixels, using a three-pixel halo for the default 7x7 window."""
    height, width = expected.shape
    total = 0.0
    for y in range(0, height, _SSIM_TILE):
        for x in range(0, width, _SSIM_TILE):
            end_y, end_x = min(y + _SSIM_TILE, height), min(x + _SSIM_TILE, width)
            top, left = max(0, y - _SSIM_RADIUS), max(0, x - _SSIM_RADIUS)
            bottom, right = min(height, end_y + _SSIM_RADIUS), min(width, end_x + _SSIM_RADIUS)
            top, left = min(top, bottom - 7), min(left, right - 7)
            _, score_map = structural_similarity(
                expected[top:bottom, left:right], observed[top:bottom, left:right],
                data_range=255, win_size=7, full=True,
            )
            center = score_map[y - top:end_y - top, x - left:end_x - left]
            total += float(center[included[y:end_y, x:end_x]].sum(dtype=np.float64))
    return float(np.clip(total / int(included.sum()), -1, 1))


def compare_frames(
    baseline: np.ndarray, actual: np.ndarray, min_similarity: str | float = "0.98",
    max_changed_fraction: str | float = "0.01", pixel_tolerance: str | int = "8",
    ignore_regions: str = "",
) -> tuple[VisualResult, np.ndarray | None]:
    """Return the verdict and a red-on-black changed-pixel mask; never resize or modify the inputs."""
    similarity_limit = _fraction(min_similarity, "min_similarity")
    fraction_limit = _fraction(max_changed_fraction, "max_changed_fraction")
    tolerance = _tolerance(pixel_tolerance)
    expected_size = _frame_size(baseline)
    observed_size = _frame_size(actual)
    included = _included_pixels(*expected_size, ignore_regions)
    if expected_size != observed_size:
        return VisualResult(False, None, None, expected_size, observed_size, "Screenshot dimensions differ."), None

    changed = (cv2.absdiff(baseline, actual).max(axis=2) > tolerance) & included
    fraction = float(changed.sum() / included.sum())
    expected_gray = cv2.cvtColor(baseline, cv2.COLOR_BGR2GRAY)
    observed_gray = cv2.cvtColor(actual, cv2.COLOR_BGR2GRAY)
    # Changes in ignored areas must not bleed into neighbouring SSIM windows.
    observed_gray[~included] = expected_gray[~included]
    similarity = _structural_score(expected_gray, observed_gray, included)
    passed = similarity >= similarity_limit and fraction <= fraction_limit
    reason = ("Visual match." if passed else "Visual regression detected.")
    mask = np.zeros_like(actual)
    mask[changed] = (0, 0, 255)
    return VisualResult(passed, similarity, fraction, expected_size, observed_size, reason), mask


def write_new_png(path: Path, frame: np.ndarray) -> None:
    """Encode before opening the destination; refuse an existing baseline or diff file."""
    if path.suffix.lower() != ".png":
        raise ValueError("The output filename must end in .png.")
    ok, encoded = cv2.imencode(".png", frame)
    if not ok:
        raise ValueError("Could not encode the screenshot.")
    with path.open("xb") as handle:
        handle.write(encoded.tobytes())
