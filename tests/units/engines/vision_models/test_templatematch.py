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


def scaled_scene(rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """A template, and a frame holding one copy at twice its size at (80, 60), which only SIFT finds."""
    small = np.random.default_rng(7).integers(40, 240, (7, 10), dtype=np.uint8)
    template = cv2.cvtColor(cv2.resize(small, (60, 42), interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR)
    scaled = cv2.resize(template, (120, 84), interpolation=cv2.INTER_LINEAR)
    return template, frame_with(noise(rng, 220, 280, 3), scaled, [(60, 80)])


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
        template, frame = scaled_scene(rng)
        helper = templated("btn.png", template)

        found, center, _ = helper.find_element(frame, "btn.png")

        assert found is True
        assert abs(center[0] - (80 + 60)) <= 6
        assert abs(center[1] - (60 + 42)) <= 6

    @pytest.mark.parametrize(
        "homography",
        [
            pytest.param([[-2, 0, 200], [0, 2, 60], [0, 0, 1]], id="mirrored"),
            pytest.param([[0.01, 0, 140], [0, 0.01, 102], [0, 0, 1]], id="collapsed"),
            pytest.param([[1, 0, 80], [0, 1, 60], [-0.02, 0, 1]], id="twisted"),
            pytest.param([[1, 0, 80], [0, 0.0625, 60], [0, 0, 1]], id="squashed"),
            pytest.param([[1, 1, 80], [0, 0.001, 60], [0, 0, 1]], id="sheared flat"),
        ],
    )
    def test_sift_rejects_an_impossible_outline(self, rng, templated, monkeypatch, homography):
        template, frame = scaled_scene(rng)
        helper = templated("btn.png", template)
        monkeypatch.setattr(
            cv2, "findHomography", lambda src, dst, *_: (np.array(homography, float), np.ones((len(src), 1), np.uint8))
        )

        with pytest.raises(RuntimeError, match="impossible shape"):
            helper.find_element(frame, "btn.png")

    @pytest.mark.parametrize(
        ("homography", "center"),
        [
            pytest.param([[0, -2, 200], [2, 0, 50], [0, 0, 1]], (200 - 42, 50 + 60), id="a quarter turn at twice the size"),
            pytest.param([[2, 0.1, 80], [0.05, 2, 60], [0.0005, 0.0002, 1]], (139, 101), id="a camera's slight tilt"),
        ],
    )
    def test_sift_accepts_a_plausible_outline(self, rng, templated, monkeypatch, homography, center):
        template, frame = scaled_scene(rng)
        helper = templated("btn.png", template)
        monkeypatch.setattr(
            cv2, "findHomography", lambda src, dst, *_: (np.array(homography, float), np.ones((len(src), 1), np.uint8))
        )

        found, located, _ = helper.find_element(frame, "btn.png")

        assert found is True
        assert located == center


class TestAssertElements:
    def test_a_template_sift_misses_does_not_stop_the_others(self, rng, tmp_path):
        frame = noise(rng, 150, 200, 3)
        present = noise(rng, 16, 24, 3)
        frame_with(frame, present, [(40, 60)])
        helper = make_helper()
        for name, image in (("absent.png", noise(rng, 30, 40, 3)), ("present.png", present)):
            cv2.imwrite(str(tmp_path / name), image)
            helper.templates.add_template(name, str(tmp_path / name))

        found, _ = helper.assert_elements(frame, ["absent.png", "present.png"], rule="any")

        assert found is True
        with pytest.raises(RuntimeError, match="assert_elements failed"):
            helper.assert_elements(frame, ["absent.png", "present.png"], rule="all")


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
