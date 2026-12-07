import os

import cv2
import numpy as np
import pytest

from optics_framework.common.models import TemplateData
from optics_framework.engines.vision_models.image_models import templatematch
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

    @pytest.mark.parametrize(("budget", "present", "decodes"), [(5800, True, 2), (7000, True, 1), (7000, False, 2)])
    def test_lazily_prepared_templates_stay_within_the_byte_budget(self, rng, tmp_path, monkeypatch, mocker, budget, present, decodes):
        template = noise(rng, 40, 40, 3)
        path = tmp_path / "button.bmp"
        cv2.imwrite(str(path), template)
        helper = make_helper()
        helper.templates.add_template("button", str(path))
        monkeypatch.setattr(templatematch, "_TEMPLATE_CACHE_BYTES", budget)
        loader = mocker.spy(templatematch, "load_template")
        frame = frame_with(noise(rng, 120, 120, 3), template, [(40, 40)]) if present else np.zeros((120, 120, 3), dtype=np.uint8)
        for _ in range(2):
            if present:
                assert helper.find_element(frame, "button")[1] == (60, 60)
            else:
                with pytest.raises(RuntimeError):
                    helper.find_element(frame, "button")
        assert loader.call_count == decodes
