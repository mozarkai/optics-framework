"""Pixel-level contracts for reusing a speculative OCR hit."""

import cv2
import numpy as np
import pytest

from optics_framework.common.ocr_probe import region_unchanged


def _label(text, ink, paper, font, scale, *, x=12):
    frame = np.full((60, 480, 3), paper, dtype=np.uint8)
    cv2.putText(frame, text, (x, 35), font, scale, ink, 1, cv2.LINE_AA)
    return frame


@pytest.mark.parametrize(
    ("text", "replacement", "ink", "paper", "font", "scale", "same"),
    [
        pytest.param("Pay", "Buy", (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.55, False, id="black-on-white"),
        pytest.param("Pay", "Buy", (255, 255, 255), (40, 105, 220), cv2.FONT_HERSHEY_SIMPLEX, 0.55, False, id="white-on-blue"),
        pytest.param("Pay", "Buy", (102, 102, 102), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.55, False, id="grey-on-white"),
        pytest.param("Save", "Sale", (205, 205, 205), (240, 240, 240), cv2.FONT_HERSHEY_DUPLEX, 0.8, False, id="subtle-edit"),
        pytest.param("Enable location sharing", "Enable location shading", (35, 125, 175), (45, 140, 90),
                     cv2.FONT_HERSHEY_TRIPLEX, 0.75, False, id="one-edit-in-a-long-label"),
        pytest.param("Save", "", (220, 220, 220), (250, 250, 250), cv2.FONT_HERSHEY_PLAIN, 1.0, False, id="disappeared"),
        pytest.param("Pay", "Pay", (102, 102, 102), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.55, True, id="unchanged"),
    ],
)
def test_hit_box_compares_label_pixels(text, replacement, ink, paper, font, scale, same):
    (width, height), descent = cv2.getTextSize(text, font, scale, 1)
    box = ((8, 31 - height), (16 + width, 39 + descent))
    old = _label(text, ink, paper, font, scale)
    new = _label(replacement, ink, paper, font, scale)

    assert region_unchanged(old, new, box) is same


@pytest.mark.parametrize("effect", ["fade", "caret-appears", "caret-disappears", "subpixel"])
def test_unchanged_label_with_minor_rendering_changes(effect):
    old = _label("Pay", (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_DUPLEX, 1.0)
    (width, height), descent = cv2.getTextSize("Pay", cv2.FONT_HERSHEY_DUPLEX, 1.0, 1)
    box = ((12, 35 - height), (12 + width, 35 + descent))
    if effect == "fade":
        new = _label("Pay", (26, 26, 26), (255, 255, 255), cv2.FONT_HERSHEY_DUPLEX, 1.0)
    elif effect == "subpixel":
        shifted = _label("Pay", (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_DUPLEX, 1.0, x=13)
        new = cv2.addWeighted(old, 0.85, shifted, 0.15, 0)
    else:
        new = old.copy()
        new[35 - height : 35 + descent, 13 + width : 15 + width] = 0
        if effect == "caret-disappears":
            old, new = new, old

    assert region_unchanged(old, new, box)


@pytest.mark.parametrize("channels", [None, 1, 3, 4], ids=["grey", "grey-channel", "color", "color-alpha"])
@pytest.mark.parametrize(("replacement", "same"), [("Pay", True), ("Buy", False)])
def test_box_clipped_at_frame_edge(channels, replacement, same):
    def clipped_label(label):
        frame = _label(label, (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.75, x=0)[:38, :45]
        if channels is None:
            return frame[:, :, 0]
        if channels == 1:
            return frame[:, :, :1]
        if channels == 4:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2BGRA)
        return frame

    assert region_unchanged(clipped_label("Pay"), clipped_label(replacement), ((-4, 16), (52, 41))) is same


@pytest.mark.parametrize(
    "box",
    [
        pytest.param(((20, 20), (20, 35)), id="zero-width"),
        pytest.param(((20, 35), (40, 34)), id="inverted"),
        pytest.param(((-4, 20), (-1, 35)), id="outside-but-margin-overlaps"),
        pytest.param(((float("nan"), 20), (40, 35)), id="nonfinite"),
        pytest.param(((20, 20),), id="malformed"),
    ],
)
def test_invalid_hit_boxes_are_rejected(box):
    frame = _label("Pay", (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.75, x=0)

    assert not region_unchanged(frame, frame.copy(), box)


@pytest.mark.parametrize("shape", [(60, 479, 3), (59, 480, 3), (60, 480), (0, 480, 3)])
def test_incompatible_frames_are_rejected(shape):
    old = _label("Pay", (0, 0, 0), (255, 255, 255), cv2.FONT_HERSHEY_SIMPLEX, 0.75)

    assert not region_unchanged(old, np.zeros(shape, dtype=np.uint8), ((8, 16), (65, 45)))


@pytest.mark.parametrize("spread", [0, 1], ids=["uniform", "near-uniform"])
def test_a_box_without_meaningful_contrast_cannot_validate_a_hit(spread):
    old = np.full((30, 60, 3), (40, 105, 220), dtype=np.uint8)
    old[10:20, 15:25] += spread

    assert not region_unchanged(old, old.copy(), ((5, 5), (45, 25)))
