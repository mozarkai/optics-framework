"""Reproduce issue #1399 and time its crop checks.

Run from the checkout root with python -m tools.bench_ocr_probe (requires Pillow).
"""

import itertools
from collections import defaultdict
from statistics import median
from time import perf_counter

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from optics_framework.common.ocr_probe import region_unchanged

FONTS = (cv2.FONT_HERSHEY_SIMPLEX, cv2.FONT_HERSHEY_DUPLEX, cv2.FONT_HERSHEY_COMPLEX_SMALL, None)
PALETTES = (
    ((0, 0, 0), (255, 255, 255)),
    ((255, 255, 255), (40, 105, 220)),
    ((102, 102, 102), (255, 255, 255)),
    ((215, 215, 215), (245, 245, 245)),
    ((36, 142, 182), (35, 155, 125)),
)
LABELS = (
    ("Pay", "Buy"),
    ("Save", "Sale"),
    ("Close", "Clone"),
    ("Cancel subscription", "Cancel subscriptions"),
    ("Read and accept the terms", "Read and except the terms"),
    ("8", "9"),
)
HOLDOUT_LABELS = (
    ("Allow", "Alloy"),
    ("Wi-Fi on", "Wi-Fi off"),
    ("Set Volume: 51%", "Set Volume: 57%"),
    ("11:30", "11:38"),
    ("I", "l"),
    ("Print receipt", "Print receipts"),
)
HOLDOUT_PALETTES = (
    ((235, 221, 60), (95, 52, 130)),
    ((200, 200, 200), (230, 230, 230)),
    ((250, 240, 245), (20, 32, 43)),
)


def cases(holdout=False):
    if holdout:
        fonts, sizes, palettes, labels, paddings = (
            (cv2.FONT_HERSHEY_TRIPLEX, None), (14, 27), HOLDOUT_PALETTES, HOLDOUT_LABELS, (0, 6)
        )
    else:
        fonts, sizes, palettes, labels, paddings = FONTS, (12, 20, 32), PALETTES, LABELS, (0, 4)
    for font, size, palette, pair in itertools.product(fonts, sizes, palettes, labels):
        for name, same, before, after, width, height in render_cases(font, size, palette, pair, holdout=holdout):
            for padding in paddings:
                box = ((12 - padding, 12 - padding), (12 + width + padding, 12 + height + padding))
                yield name, same, before, after, box


def render_cases(font, size, palette, pair, *, holdout):
    ink, paper = palette
    label, replacement = pair
    if font is None:
        face = ImageFont.load_default(size=size)
        _, top, width, bottom = face.getbbox(label)
        height = bottom - top
        baseline = 12 - top
        scale, thickness = 0, 0
    else:
        scale = size / 22
        thickness = max(1, round(size / 12))
        (width, height), descent = cv2.getTextSize(label, font, scale, thickness)
        height += descent
        baseline = 12 + height - descent
    shape = (height + 24, width + 42, 3)
    background = np.full(shape, paper, dtype=np.uint8)
    if holdout:
        ramp = np.round(np.linspace(-3, 3, shape[1], dtype=np.float32)).astype(np.int16)
        background = (background + ramp[None, :, None]).astype(np.uint8)

    def render(text, color=ink, shift=0):
        if font is None:
            image = Image.fromarray(background)
            ImageDraw.Draw(image).text((12 + shift, baseline), text, fill=color, font=face)
            return np.array(image)
        frame = background.copy()
        cv2.putText(frame, text, (12 + shift, baseline), font, scale, color, thickness, cv2.LINE_AA)
        return frame

    before = render(label)
    fade_amount = 0.15 if holdout else 0.10
    fade = tuple(round(old * (1 - fade_amount) + bg * fade_amount) for old, bg in zip(ink, paper))
    caret = before.copy()
    caret[11 : 13 + height, 12 + width + 1 : 12 + width + 1 + max(1, size // 16)] = ink
    shift_amount = 0.25 if holdout else 0.15
    subpixel = cv2.addWeighted(before, 1 - shift_amount, render(label, shift=1), shift_amount, 0)
    for name, after, same in (
        ("edit", render(replacement), False),
        ("disappeared", render(""), False),
        ("unchanged", before.copy(), True),
        ("fade", render(label, fade), True),
        ("caret", caret, True),
        ("subpixel", subpixel, True),
    ):
        yield name, same, before, after, width, height


def original(old, new, box):
    if new is None or old.shape != new.shape:
        return False
    height, width = old.shape[:2]
    (left, top), (right, bottom) = box
    left, top = max(int(left) - 4, 0), max(int(top) - 4, 0)
    right, bottom = min(int(right) + 4, width), min(int(bottom) + 4, height)
    if right <= left or bottom <= top:
        return False
    before = old[top:bottom, left:right].astype(np.int16)
    after = new[top:bottom, left:right].astype(np.int16)
    return float(np.abs(before - after).mean()) <= 12.0


def normalized_mean(old, new, box):
    (left, top), (right, bottom) = box
    crop = np.s_[max(top - 4, 0) : bottom + 4, max(left - 4, 0) : right + 4]
    before, after = old[crop], new[crop]
    contrast = np.ptp(before.reshape(-1, 3), axis=0).mean()
    return contrast > 0 and cv2.absdiff(before, after).mean() <= 0.04 * contrast


def report(check, samples):
    wrong = defaultdict(int)
    for kind, same, old, new, box in samples:
        if check(old, new, box) != same:
            wrong[kind] += 1
    timings = []
    for _ in range(5):
        start = perf_counter()
        for _, _, old, new, box in samples:
            check(old, new, box)
        timings.append((perf_counter() - start) * 1e6 / len(samples))
    print(f"{check.__name__:18} {len(samples) - sum(wrong.values())}/{len(samples)} correct, "
          f"{median(timings):.2f} us/check, errors {dict(wrong)}")


if __name__ == "__main__":
    for holdout in (False, True):
        print("Holdout" if holdout else "Development")
        samples = list(cases(holdout))
        for check in (original, normalized_mean, region_unchanged):
            report(check, samples)
