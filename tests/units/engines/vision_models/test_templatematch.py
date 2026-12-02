import cv2
import numpy as np
import pytest

from optics_framework.common.models import TemplateData
from optics_framework.engines.vision_models.image_models.templatematch import (
    TemplateMatchingHelper,
    _Hit,
    _INDEX_MISS,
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


@pytest.fixture
def templated(tmp_path):
    def _make(name: str, image: np.ndarray, **capabilities) -> TemplateMatchingHelper:
        path = tmp_path / name
        cv2.imwrite(str(path), image)
        helper = make_helper(**capabilities)
        helper.templates.add_template(name, str(path))
        return helper

    return _make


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


class TestConstantExactIndex:
    """Exact mode indexed selection (negative index scans every candidate)."""

    def test_negative_index_selects_last_exact_copy(self, rng):
        # 64 grayscale-identical but colour-different decoys precede one exact
        # BGR copy; index=-1 counts from the end and must land on the copy,
        # not fall through to SIFT. Each decoy shares its pixels' OpenCV gray
        # with the template (so matchTemplate reports them) but differs in BGR
        # (so pixel verification rejects them).
        same_gray = {
            (0, 0, 34): (0, 17, 0),   # both OpenCV-gray 10
            (0, 17, 0): (0, 0, 34),
            (0, 0, 68): (0, 17, 34),  # both OpenCV-gray 20
            (0, 17, 34): (0, 0, 68),
        }
        colours = list(same_gray)
        flat = np.array([colours[rng.integers(0, 4)] for _ in range(100)], dtype=np.uint8)
        template = flat.reshape(10, 10, 3)
        decoy = np.array([same_gray[tuple(c)] for c in flat], dtype=np.uint8).reshape(10, 10, 3)
        frame = noise(rng, 200, 200, 3)
        decoy_spots = [(y, x) for y in range(0, 80, 10) for x in range(0, 80, 10)]
        frame_with(frame, decoy, decoy_spots)
        copy_y, copy_x = 120, 130
        frame_with(frame, template, [(copy_y, copy_x)])

        found = make_helper()._match_template_fast(frame, template, 1.0, -1)

        assert found is not None, "index=-1 fell through to SIFT instead of the exact copy"
        assert found[1] == (copy_x + 5, copy_y + 5)

    def test_exact_mode_does_not_materialise_every_window(self, rng):
        # A uniform 1920x1080 frame with a 10x10 constant template has ~2M
        # matching windows; index=None must stop after the first verified hit.
        template = np.full((10, 10, 3), 128, dtype=np.uint8)
        frame = np.full((1080, 1920, 3), 128, dtype=np.uint8)

        constructions = []

        class CountingHit(_Hit):
            def __new__(cls, *args, **kwargs):
                constructions.append(None)
                return super().__new__(cls)

        import optics_framework.engines.vision_models.image_models.templatematch as tm

        orig = tm._Hit
        tm._Hit = CountingHit
        try:
            found = make_helper()._match_template_fast(frame, template, 1.0, None)
        finally:
            tm._Hit = orig

        assert found is not None
        assert len(constructions) < 100, f"too many _Hit constructions: {len(constructions)}"

    def test_overlapping_windows_collapse_to_one_group(self, rng):
        # One 11x11 constant patch holds four overlapping 10x10 windows.
        # ``index`` counts visual groups: index=0 matches, index=1 is a miss.
        patch = np.full((11, 11, 3), 128, dtype=np.uint8)
        template = patch[:10, :10]
        frame = noise(rng, 60, 60, 3)
        frame_with(frame, patch, [(20, 20)])

        helper = make_helper()
        assert helper._match_template_fast(frame, template, 1.0, 0) is not None
        assert helper._match_template_fast(frame, template, 1.0, 1) is _INDEX_MISS

    def test_isolated_exact_copy_index_zero_matches(self, rng):
        template = noise(rng, 16, 24, 3)
        frame = noise(rng, 120, 150, 3)
        y, x = 40, 50
        frame_with(frame, template, [(y, x)])

        found = make_helper()._match_template_fast(frame, template, 1.0, 0)

        assert found is not None
        assert found[1] == (x + 12, y + 8)

    def test_sixty_five_separated_copies_index_sixty_four_matches(self, rng):
        template = noise(rng, 8, 8, 3)
        frame = noise(rng, 200, 200, 3)
        spots = [(y, x) for y in range(0, 180, 10) for x in range(0, 180, 10)]
        frame_with(frame, template, spots)  # 18x18 = 324 copies

        found = make_helper()._match_template_fast(frame, template, 1.0, 64)

        assert found is not None
        expected_y = (64 // 18) * 10
        expected_x = (64 % 18) * 10
        assert found[1] == (expected_x + 4, expected_y + 4)

    def test_one_pixel_edit_is_not_a_perfect_match(self, rng):
        template = noise(rng, 16, 24, 3)
        frame = noise(rng, 120, 150, 3)
        y, x = 40, 50
        frame_with(frame, template, [(y, x)])
        frame[y + 8, x + 12] ^= np.uint8(1)

        assert make_helper()._match_template_fast(frame, template, 1.0, None) is None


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


class TestThresholdCapabilities:
    """``corr_threshold`` and ``sift_ratio`` tune one stage each."""

    @staticmethod
    def _gradient_match() -> tuple[np.ndarray, np.ndarray]:
        # A one-dimensional ramp has no SIFT keypoints, so only the
        # correlation stage can find this copy.
        template = cv2.cvtColor(
            np.tile(np.linspace(30, 220, 40, dtype=np.uint8), (30, 1)),
            cv2.COLOR_GRAY2BGR,
        )
        frame = noise(np.random.default_rng(5), 120, 150, 3)
        copy = template.copy()
        h, w = copy.shape[:2]
        bh, bw = int(h * 0.3), int(w * 0.3)
        copy[h // 2 - bh // 2 : h // 2 + bh // 2, w // 2 - bw // 2 : w // 2 + bw // 2] = 20
        paste(frame, copy, 40, 50)
        return template, frame

    @staticmethod
    def _scaled_match(rng) -> tuple[np.ndarray, np.ndarray]:
        template = blocky(7, 84, 120)
        frame = frame_with(blocky_frame(rng), resized(template, 0.5), [(100, 150)])
        return template, frame

    @staticmethod
    def _warped_match() -> tuple[np.ndarray, np.ndarray]:
        # Rotation plus perspective: the fast path tops out near 0.35, while
        # SIFT needs a ratio above 0.7 to recover the occurrence.
        template = blocky(8, 84, 120)
        h, w = template.shape[:2]
        rotation = cv2.getRotationMatrix2D((w / 2, h / 2), 20, 0.7)
        shear = cv2.getPerspectiveTransform(
            np.float32([[0, 0], [w, 0], [w, h], [0, h]]),
            np.float32([[0.2 * w, 0], [w, 0], [w, h], [0, h]]),
        )
        warp = shear @ np.vstack([rotation, [0, 0, 1]])
        cos, sin = abs(warp[0, 0]), abs(warp[0, 1])
        size = (int(h * sin + w * cos) + 20, int(h * cos + w * sin) + 20)
        occurrence = cv2.warpPerspective(
            template, warp, size, flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
        )
        frame = blocky_frame(np.random.default_rng(8))
        frame_with(frame, occurrence, [(100, 150)])
        return template, frame

    def test_corr_threshold_controls_the_fast_path(self):
        template, frame = self._gradient_match()

        found, center, _ = make_helper(corr_threshold=0.7).element_exist(frame, template)
        assert found is True
        assert center == (70, 55)

    def test_high_corr_threshold_rejects_the_gradient_copy(self):
        template, frame = self._gradient_match()
        helper = make_helper(corr_threshold=0.95)

        with pytest.raises(RuntimeError, match="SIFT feature detection failed"):
            helper.element_exist(frame, template)

    def test_sift_ratio_does_not_change_the_correlation_threshold(self):
        template, frame = self._gradient_match()

        # The copy scores ~0.89; only a corr_threshold leaked from sift_ratio
        # would reject it, and this template cannot fall back to SIFT.
        found, center, _ = make_helper(sift_ratio=0.99).element_exist(frame, template)

        assert found is True
        assert center == (70, 55)

    def test_sift_ratio_controls_the_fallback(self, rng):
        template, frame = self._scaled_match(rng)

        assert make_helper().element_exist(frame, template)

    def test_zero_sift_ratio_rejects_the_scaled_template(self, rng):
        template, frame = self._scaled_match(rng)
        helper = make_helper(sift_ratio=0.0)

        with pytest.raises(RuntimeError, match="Not enough good matches found"):
            helper.element_exist(frame, template)

    def test_corr_threshold_does_not_loosen_the_sift_ratio(self):
        template, frame = self._warped_match()

        # SIFT rejects this copy at ratio 0.6 but finds it at 0.85. Setting
        # corr_threshold to 0.6 must leave the fallback's ratio at 0.85.
        found, center, _ = make_helper(corr_threshold=0.6).element_exist(frame, template)
        assert found is True
        assert abs(center[0] - 216) <= 8
        assert abs(center[1] - 137) <= 8

    def test_confidence_level_still_loosens_the_sift_ratio_without_a_capability(self):
        template, frame = self._warped_match()
        helper = make_helper()

        with pytest.raises(RuntimeError, match="Not enough good matches found"):
            helper.element_exist(frame, template, confidence_level=0.6)

    def test_confidence_level_0_85_recovers_the_warped_template(self):
        template, frame = self._warped_match()

        found, center, _ = make_helper().element_exist(frame, template, confidence_level=0.85)
        assert found is True
        assert abs(center[0] - 216) <= 8
        assert abs(center[1] - 137) <= 8

    def test_assert_elements_uses_the_configured_sift_ratio(self, rng, templated):
        template, frame = self._scaled_match(rng)

        assert templated("btn.png", template).assert_elements(frame, ["btn.png"])[0] is True

    def test_assert_elements_with_zero_sift_ratio_raises(self, rng, templated):
        template, frame = self._scaled_match(rng)
        helper = templated("btn.png", template, sift_ratio=0.0)

        with pytest.raises(RuntimeError, match="Not enough good matches found"):
            helper.assert_elements(frame, ["btn.png"])

    @pytest.mark.parametrize(
        "capabilities",
        [
            {"corr_threshold": 1.5},
            {"corr_threshold": -0.1},
            {"corr_threshold": "strict"},
            {"sift_ratio": 1.1},
            {"sift_ratio": -0.1},
        ],
    )
    def test_invalid_thresholds_are_rejected(self, capabilities):
        with pytest.raises(ValueError, match="must be"):
            make_helper(**capabilities)
