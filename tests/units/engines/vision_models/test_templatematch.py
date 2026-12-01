import os

import cv2
import numpy as np
import pytest

from optics_framework.common.models import TemplateData
from optics_framework.engines.vision_models.image_models.templatematch import (
    TemplateMatchingHelper,
)


def make_helper(**capabilities) -> TemplateMatchingHelper:
    config: dict = {"templates": TemplateData()}
    if capabilities:
        config["capabilities"] = capabilities
    return TemplateMatchingHelper(config=config)


def noise(rng: np.random.Generator, *shape: int) -> np.ndarray:
    return rng.integers(0, 255, shape, dtype=np.uint8)


def paste(frame: np.ndarray, template: np.ndarray, y: int, x: int) -> None:
    h, w = template.shape[:2]
    frame[y : y + h, x : x + w] = template


def frame_with(frame: np.ndarray, template: np.ndarray, spots: list) -> np.ndarray:
    for y, x in spots:
        paste(frame, template, y, x)
    return frame


def blocky(seed: int, h: int, w: int) -> np.ndarray:
    """A flat-shaded pattern that, like UI, stays recognisable when resized."""
    cells = np.random.default_rng(seed).integers(40, 220, (7, 10), dtype=np.uint8)
    return cv2.cvtColor(cv2.resize(cells, (w, h), interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR)


def resized(image: np.ndarray, scale: float) -> np.ndarray:
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    return cv2.resize(image, None, fx=scale, fy=scale, interpolation=interpolation)


def blocky_frame(rng: np.random.Generator) -> np.ndarray:
    cells = rng.integers(0, 255, (30, 40), dtype=np.uint8)
    return cv2.cvtColor(cv2.resize(cells, (400, 300), interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR)


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(1234)


@pytest.fixture
def helper() -> TemplateMatchingHelper:
    return make_helper()


class TestOtherScreenSize:
    def test_scale_range_widens_the_sweep(self, rng):
        template = blocky(7, 84, 120)
        frame = frame_with(blocky_frame(rng), resized(template, 0.5), [(100, 150)])

        assert make_helper()._match_template_fast(frame, template, 0.85, None) is None
        assert make_helper(scale_range=[0.45, 1.0])._match_template_fast(frame, template, 0.85, None)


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


class TestColour:
    """Grayscale matching sees one shape for buttons that differ only in colour; the colour check tells them apart."""

    @pytest.mark.parametrize(
        ("screen", "found"),
        [
            pytest.param(checkout_screen((colour_button(BLUE), 220, 300)), True, id="same colour"),
            pytest.param(white_balance(checkout_screen((colour_button(BLUE), 220, 300)), (0.88, 1.0, 1.12)), True, id="camera white balance"),
            pytest.param(white_balance(checkout_screen((colour_button(BLUE), 220, 300)), (0.72, 0.93, 1.12)), True, id="night shift"),
            pytest.param(checkout_screen((colour_button(ORANGE), 220, 300)), False, id="other hue"),
            pytest.param(checkout_screen((colour_button(GRAY), 220, 300)), False, id="grey disabled state"),
        ],
    )
    def test_match_requires_the_template_colour(self, screen, found, tmp_path):
        cv2.imwrite(str(tmp_path / "pay.png"), colour_button(BLUE))
        helper = make_helper()
        helper.templates.add_template("pay.png", str(tmp_path / "pay.png"))

        if found:
            assert helper.find_element(screen, "pay.png")[1] == (390, 248)
        else:
            with pytest.raises(RuntimeError, match="good matches|colours differ"):
                helper.find_element(screen, "pay.png")

    def test_index_counts_only_same_coloured_matches(self, tmp_path):
        cv2.imwrite(str(tmp_path / "pay.png"), colour_button(BLUE))
        helper = make_helper()
        helper.templates.add_template("pay.png", str(tmp_path / "pay.png"))
        screen = checkout_screen((colour_button(ORANGE), 120, 300), (colour_button(BLUE), 320, 300))

        assert helper.find_element(screen, "pay.png", index=0)[1] == (390, 348)

    def test_colour_check_can_be_turned_off(self):
        screen = checkout_screen((colour_button(ORANGE), 220, 300))

        assert make_helper(max_chroma_distance=None).element_exist(screen, colour_button(BLUE))[1] == (390, 248)

    def test_a_mostly_white_icon_is_told_apart_by_its_colour(self):
        def bell(bgr):
            icon = np.full((48, 48, 3), 255, np.uint8)
            cv2.circle(icon, (24, 24), 16, bgr, -1)
            cv2.rectangle(icon, (20, 8), (28, 40), (255, 255, 255), -1)
            return icon

        screen = checkout_screen((bell((60, 170, 60)), 220, 300))
        red_bell = bell((50, 50, 210))
        helper = make_helper()

        with pytest.raises(RuntimeError, match="good matches|colours differ"):
            helper.element_exist(screen, red_bell)


class TestTemplateCache:
    @pytest.mark.parametrize("change_size", [False, True], ids=["mtime_only", "size_change"])
    def test_modified_template_file_invalidates_cache(self, rng, tmp_path, change_size):
        # Equal-dimension BMPs have identical file sizes, isolating mtime invalidation.
        tpl_a = noise(rng, 20, 28, 3)
        tpl_b = noise(rng, 24, 32, 3) if change_size else noise(rng, 20, 28, 3)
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
        expected_center = (90 + 16, 70 + 12) if change_size else (90 + 14, 70 + 10)
        assert helper.find_element(frame_b, "btn.bmp")[1] == expected_center
