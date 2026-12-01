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


class TestPerfectMatch:
    def test_low_contrast_exact_copy_matches_at_full_confidence(self, rng):
        # The lower the template's contrast, the further an identical patch
        # lands below 1.0, so any fixed epsilon would reopen the bug here.
        template = rng.integers(120, 136, (42, 60, 3), dtype=np.uint8)
        frame = noise(rng, 220, 280, 3)
        y, x = 60, 80
        frame_with(frame, template, [(y, x)])

        found = make_helper()._match_template_fast(frame, template, 1.0, None)

        assert found is not None
        assert found[1] == (x + 30, y + 21)

    def test_one_changed_pixel_is_not_a_perfect_match(self, rng):
        template = noise(rng, 16, 24, 3)
        frame = noise(rng, 120, 150, 3)
        y, x = 40, 50
        frame_with(frame, template, [(y, x)])
        frame[y + 8, x + 12] ^= np.uint8(1)

        assert make_helper()._match_template_fast(frame, template, 1.0, None) is None

    def test_changed_pixel_with_same_grayscale_is_not_a_perfect_match(self, rng):
        # Grayscale collapses (128, 128, 128) and (129, 128, 128) to the same
        # value; verifying on grayscale would falsely accept the change.
        template = np.full((16, 24, 3), 128, dtype=np.uint8)
        frame = noise(rng, 120, 150, 3)
        y, x = 40, 50
        frame_with(frame, template, [(y, x)])
        frame[y + 8, x + 12] = np.uint8(129)

        assert make_helper()._match_template_fast(frame, template, 1.0, None) is None

    def test_constant_template_exact_copy_matches_at_full_confidence(self, rng):
        # A constant template correlates at ~1.0 everywhere, so peak-based
        # discovery alone cannot locate its exact copies.
        template = np.full((10, 10, 3), 128, dtype=np.uint8)
        frame = noise(rng, 120, 150, 3)
        y, x = 33, 47
        frame_with(frame, template, [(y, x)])

        found = make_helper()._match_template_fast(frame, template, 1.0, None)

        assert found is not None
        assert found[1] == (x + 5, y + 5)

    def test_constant_template_no_exact_copy_is_not_a_perfect_match(self, rng):
        template = np.full((10, 10, 3), 128, dtype=np.uint8)
        frame = noise(rng, 120, 150, 3)
        # No region is uniformly 128.
        assert make_helper()._match_template_fast(frame, template, 1.0, None) is None

    def test_index_beyond_refine_cap_finds_exact_copy(self, rng):
        # More exact copies than _REFINE_CAP: indexed selection must not be
        # truncated by the refinement cap.
        template = noise(rng, 8, 8, 3)
        frame = noise(rng, 200, 200, 3)
        spots = [(y, x) for y in range(0, 180, 10) for x in range(0, 180, 10)]
        frame_with(frame, template, spots)
        helper = make_helper()

        # 18x18 = 324 copies; index 300 should select one of them.
        found = helper._match_template_fast(frame, template, 1.0, 300)

        assert found is not None
        # 300th copy in reading order: row 300 // 18 = 16, col 300 % 18 = 12
        expected_y = (300 // 18) * 10
        expected_x = (300 % 18) * 10
        assert found[1] == (expected_x + 4, expected_y + 4)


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

    def test_exact_copy_found_at_full_confidence(self, templated):
        # The correlation peak for an identical patch lands just below 1.0; a
        # raw comparison made the top of the range impossible to satisfy.
        for seed in range(20):
            rng = np.random.default_rng(seed)
            template = noise(rng, 16, 24, 3)
            frame = noise(rng, 120, 150, 3)
            y, x = 40, 50
            frame_with(frame, template, [(y, x)])
            name = f"perfect-{seed}.png"
            helper = templated(name, template)

            found, center, bbox = helper.find_element(frame, name, confidence_level=1.0)

            assert found is True, f"exact copy missed at seed {seed}"
            assert center == (x + 12, y + 8)
            assert bbox == ((x, y), (x + 24, y + 16))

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
