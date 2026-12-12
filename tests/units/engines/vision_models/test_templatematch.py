import os

import cv2
import numpy as np
import pytest

from optics_framework.common.models import TemplateData
from optics_framework.engines.vision_models.image_models.templatematch import (
    TemplateMatchingHelper,
)


def make_helper() -> TemplateMatchingHelper:
    return TemplateMatchingHelper(config={"templates": TemplateData()})


def noise(rng: np.random.Generator, *shape: int) -> np.ndarray:
    return rng.integers(0, 255, shape, dtype=np.uint8)


def paste(frame: np.ndarray, template: np.ndarray, y: int, x: int) -> None:
    h, w = template.shape[:2]
    frame[y : y + h, x : x + w] = template


def frame_with(frame: np.ndarray, template: np.ndarray, spots: list) -> np.ndarray:
    for y, x in spots:
        paste(frame, template, y, x)
    return frame


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(1234)


@pytest.fixture
def helper() -> TemplateMatchingHelper:
    return make_helper()


class TestElementExist:
    def test_offset_applied_to_fast_path_center(self, rng, helper):
        template = noise(rng, 16, 24, 3)
        frame = noise(rng, 120, 150, 3)
        y, x = 40, 60
        frame_with(frame, template, [(y, x)])

        _, center, bbox = helper.element_exist(frame, template, offset=[5, -7])

        assert center == (x + 12 + 5, y + 8 + 7)  # center_x += dx, center_y -= dy
        assert bbox == [(x, y), (x + 24, y + 16)]


class TestFindElement:
    @pytest.fixture
    def templated(self, tmp_path):
        def _make(name: str, image: np.ndarray) -> TemplateMatchingHelper:
            path = tmp_path / name
            cv2.imwrite(str(path), image)
            helper = make_helper()
            helper.templates.add_template(name, str(path))
            return helper

        return _make

    def test_index_miss_returns_none_not_sift_false_positive(self, rng, templated):
        template = noise(rng, 16, 24, 3)
        frame = noise(rng, 150, 200, 3)
        frame_with(frame, template, [(20, 30), (90, 120)])
        helper = templated("btn.png", template)

        assert helper.find_element(frame, "btn.png", index=5) is None

    def test_default_index_takes_the_templates_own_row_over_look_alikes(self, templated):
        # #1746: rows of one shape with another label clear confidence_level too, and come first on screen.
        frame = np.full((12 * 150 + 40, 940, 3), 245, np.uint8)
        for row in range(12):
            y = 20 + row * 150
            cv2.rectangle(frame, (20, y + 10), (900, y + 140), (200, 200, 200), 3)
            cv2.circle(frame, (90, y + 75), 40, (60, 120, 220), -1)
            cv2.putText(frame, f"Row {row + 1}", (160, y + 95), cv2.FONT_HERSHEY_SIMPLEX, 2, (30, 30, 30), 5)
        row_9 = 20 + 8 * 150
        helper = templated("row_9.png", frame[row_9 : row_9 + 150, 20:920].copy())

        assert helper.find_element(frame, "row_9.png", index=0)[1] == (470, row_9 + 75)

    def test_index_counts_noisy_copies_of_the_template(self, templated):
        rng = np.random.default_rng(1746)
        button = np.full((120, 420, 3), 255, np.uint8)
        cv2.rectangle(button, (4, 4), (415, 115), (40, 110, 230), -1)
        cv2.putText(button, "Add to cart", (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (255, 255, 255), 4)
        frame = np.full((1400, 600, 3), 235, np.uint8)
        for copy in range(4):
            shift = np.float32([[1, 0, rng.uniform(-0.5, 0.5)], [0, 1, rng.uniform(-0.5, 0.5)]])
            paste(frame, cv2.warpAffine(button, shift, (420, 120), borderMode=cv2.BORDER_REPLICATE), 40 + copy * 330, 90)
        frame = cv2.imdecode(cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 60])[1], cv2.IMREAD_COLOR)
        frame = np.clip(frame + rng.normal(0, 8, frame.shape), 0, 255).astype(np.uint8)
        helper = templated("cart.png", button)

        rows = [helper.find_element(frame, "cart.png", index=i)[1][1] for i in range(4)]
        assert [round((y - 100) / 330) for y in rows] == [0, 1, 2, 3]
        assert helper.find_element(frame, "cart.png", index=4) is None

    def test_scaled_template_falls_back_to_sift(self, rng, templated):
        small = np.random.default_rng(7).integers(40, 240, (7, 10), dtype=np.uint8)
        template = cv2.cvtColor(
            cv2.resize(small, (60, 42), interpolation=cv2.INTER_NEAREST),
            cv2.COLOR_GRAY2BGR,
        )
        frame = noise(rng, 220, 280, 3)
        scaled = cv2.resize(template, (120, 84), interpolation=cv2.INTER_LINEAR)
        y, x = 60, 80
        frame_with(frame, scaled, [(y, x)])
        helper = templated("btn.png", template)

        found, center, _ = helper.find_element(frame, "btn.png")

        assert found is True
        assert abs(center[0] - (x + 60)) <= 6
        assert abs(center[1] - (y + 42)) <= 6


def colour_button(bgr: tuple[int, int, int]) -> np.ndarray:
    button = np.full((56, 180, 3), 245, np.uint8)
    cv2.rectangle(button, (4, 4), (175, 51), bgr, -1)
    cv2.putText(button, "Pay now", (24, 37), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
    return button


def checkout_screen(*buttons: tuple[np.ndarray, int, int]) -> np.ndarray:
    frame = np.full((600, 900, 3), 250, np.uint8)
    cv2.putText(frame, "Checkout", (40, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (30, 30, 30), 3)
    for button, y, x in buttons:
        paste(frame, button, y, x)
    return frame


def white_balance(image: np.ndarray, gains: tuple[float, float, float]) -> np.ndarray:
    return np.clip(image.astype(np.float32) * np.array(gains), 0, 255).astype(np.uint8)


BLUE, ORANGE, GRAY = (220, 110, 30), (30, 140, 245), (150, 150, 150)


def bell(bgr: tuple[int, int, int]) -> np.ndarray:
    """A mostly white icon: a coloured disc with a white bar."""
    icon = np.full((48, 48, 3), 255, np.uint8)
    cv2.circle(icon, (24, 24), 16, bgr, -1)
    cv2.rectangle(icon, (20, 8), (28, 40), (255, 255, 255), -1)
    return icon


def colour_blocks(seed: int, h: int, w: int, hue_turn: float = 0.0) -> np.ndarray:
    """A flat-shaded coloured pattern with enough corners for SIFT; ``hue_turn`` rotates its a*b* at fixed lightness."""
    rng = np.random.default_rng(seed)
    lightness = rng.uniform(25, 85, (7, 10))
    chroma, hue = rng.uniform(30, 60, (7, 10)), rng.uniform(0, 2 * np.pi, (7, 10)) + np.radians(hue_turn)
    lab = np.dstack([lightness, chroma * np.cos(hue), chroma * np.sin(hue)]).astype(np.float32)
    cells = (np.clip(cv2.cvtColor(lab, cv2.COLOR_LAB2BGR), 0, 1) * 255).astype(np.uint8)
    return cv2.resize(cells, (w, h), interpolation=cv2.INTER_NEAREST)


def dark_icon(bgr: tuple[int, int, int]) -> np.ndarray:
    """A dark-mode icon: a coloured ring on black, with no light neutral pixel to read a tint from."""
    icon = np.zeros((48, 48, 3), np.uint8)
    cv2.circle(icon, (24, 24), 16, bgr, 6)
    cv2.rectangle(icon, (21, 12), (27, 36), bgr, -1)
    return icon


def two_tone(outer: tuple[int, int, int], inner: tuple[int, int, int]) -> np.ndarray:
    """A control with no neutral pixel at all."""
    tile = np.full((60, 120, 3), outer, np.uint8)
    cv2.rectangle(tile, (20, 15), (100, 45), inner, -1)
    cv2.circle(tile, (60, 30), 10, outer, -1)
    return tile


def badge(bgr: tuple[int, int, int]) -> np.ndarray:
    """A grey glyph on white whose only colour is a small status dot."""
    icon = np.full((96, 96, 3), 255, np.uint8)
    cv2.rectangle(icon, (14, 14), (82, 82), (90, 90, 90), 3)
    cv2.line(icon, (30, 48), (66, 48), (90, 90, 90), 3)
    cv2.circle(icon, (72, 24), 4, bgr, -1)
    return icon


def status_icon(dot: tuple[int, int, int], body: tuple[int, int, int] = BLUE) -> np.ndarray:
    """An icon with a status dot: most of its colour is the body, so the dot is a small part of the colour."""
    icon = np.full((96, 96, 3), 255, np.uint8)
    cv2.rectangle(icon, (10, 30), (70, 86), body, -1)
    cv2.circle(icon, (80, 16), 8, dot, -1)
    return icon


BLUE_BUTTON_CENTRE = (390, 248)


class TestColour:
    """Grayscale matching sees one shape for controls that differ only in colour; the colour check tells them apart."""

    @pytest.mark.parametrize(
        ("template", "screen", "centre"),
        [
            pytest.param(colour_button(BLUE), checkout_screen((colour_button(BLUE), 220, 300)), BLUE_BUTTON_CENTRE, id="same colour"),
            pytest.param(colour_button(BLUE), white_balance(checkout_screen((colour_button(BLUE), 220, 300)), (0.88, 1.0, 1.12)), BLUE_BUTTON_CENTRE, id="camera white balance"),
            pytest.param(colour_button(BLUE), white_balance(checkout_screen((colour_button(BLUE), 220, 300)), (0.72, 0.93, 1.12)), BLUE_BUTTON_CENTRE, id="night shift"),
            pytest.param(colour_button(BLUE), checkout_screen((colour_button(ORANGE), 220, 300)), None, id="other hue"),
            pytest.param(colour_button(BLUE), checkout_screen((colour_button(GRAY), 220, 300)), None, id="grey disabled state"),
            pytest.param(bell((50, 50, 210)), checkout_screen((bell((60, 170, 60)), 220, 300)), None, id="mostly white icon of another hue"),
            pytest.param(dark_icon((0, 200, 0)), checkout_screen((dark_icon((0, 200, 0)), 220, 300)), (324, 244), id="dark-mode icon"),
            pytest.param(
                two_tone((200, 150, 120), (160, 120, 96)),
                checkout_screen((two_tone((150, 150, 150), (120, 120, 120)), 220, 300)),
                None, id="grey copy of a control with no neutral pixel",
            ),
            pytest.param(badge((0, 0, 230)), checkout_screen((badge((0, 160, 0)), 220, 300)), None, id="small status dot of another hue"),
            pytest.param(status_icon((30, 30, 220)), checkout_screen((status_icon((40, 170, 40)), 220, 300)), None, id="status dot of another hue on a coloured icon"),
            pytest.param(status_icon((30, 30, 220), (30, 30, 220)), checkout_screen((status_icon((40, 170, 40), (30, 30, 220)), 220, 300)), None, id="status dot of another hue on an icon of its old hue"),
        ],
    )
    def test_match_requires_the_template_colour(self, template, screen, centre):
        if centre is not None:
            assert make_helper().element_exist(screen, template)[1] == centre
            return
        # The shape is on the screen: without the colour check it matches, so the colour check is what rejects it.
        assert make_helper(max_chroma_distance=None).element_exist(screen, template)
        helper = make_helper()
        with pytest.raises(RuntimeError):
            helper.element_exist(screen, template)

    @pytest.mark.parametrize(
        ("hue_turn", "found"),
        [pytest.param(0, True, id="same colour"), pytest.param(180, False, id="other hue")],
    )
    def test_the_sift_fallback_checks_colour_too(self, rng, hue_turn, found):
        template = colour_blocks(7, 42, 60)
        frame = noise(rng, 220, 280, 3)
        frame_with(frame, colour_blocks(7, 84, 120, hue_turn), [(60, 80)])
        assert make_helper(max_chroma_distance=None).element_exist(frame, template)
        helper = make_helper()

        if found:
            assert helper.element_exist(frame, template)
        else:
            with pytest.raises(RuntimeError, match="colours differ"):
                helper.element_exist(frame, template)

    @pytest.mark.parametrize(
        ("screen", "centre"),
        [
            pytest.param(checkout_screen((colour_button(ORANGE), 120, 300), (colour_button(BLUE), 320, 300)), (390, 348), id="skips a wrong-coloured match"),
            pytest.param(checkout_screen((colour_button(ORANGE), 220, 300)), None, id="no same-coloured match"),
            pytest.param(
                checkout_screen((colour_button(ORANGE), 120, 300), (cv2.resize(colour_button(BLUE), (207, 64)), 320, 300)),
                (404, 351), id="a same-coloured match at another scale",
            ),
        ],
    )
    def test_index_counts_only_same_coloured_matches(self, tmp_path, screen, centre):
        cv2.imwrite(str(tmp_path / "pay.png"), colour_button(BLUE))
        helper = make_helper()
        helper.templates.add_template("pay.png", str(tmp_path / "pay.png"))

        found = helper.find_element(screen, "pay.png", index=0)

        assert (found[1] if found else None) == centre


class TestTemplateCache:
    def test_modified_template_file_invalidates_cache(self, rng, tmp_path):
        # Equal-dimension BMPs have identical file sizes, isolating mtime invalidation.
        tpl_a = noise(rng, 20, 28, 3)
        tpl_b = noise(rng, 20, 28, 3)
        path = tmp_path / "btn.bmp"
        cv2.imwrite(str(path), tpl_a)

        helper = make_helper()
        helper.templates.add_template("btn.bmp", str(path))

        frame_a = frame_with(noise(rng, 140, 180, 3), tpl_a, [(20, 30)])
        assert helper.find_element(frame_a, "btn.bmp")[1] == (30 + 14, 20 + 10)
        assert helper.find_element(frame_a, "btn.bmp")[1] == (30 + 14, 20 + 10)

        cv2.imwrite(str(path), tpl_b)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        frame_b = frame_with(noise(rng, 140, 180, 3), tpl_b, [(70, 90)])
        assert helper.find_element(frame_b, "btn.bmp")[1] == (90 + 14, 70 + 10)
