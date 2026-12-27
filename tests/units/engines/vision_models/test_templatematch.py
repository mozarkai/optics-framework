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


class TestAssertEachDefault:
    def test_an_engine_returning_none_for_a_miss_reads_as_absent(self, rng):
        from optics_framework.common.image_interface import ImageInterface

        class NoneOnMiss(ImageInterface):
            def element_exist(self, input_data, reference_data):
                return False, (None, None), None

            def find_element(self, input_data, image, index=None):
                return None

            def assert_elements(self, input_data, elements, rule="any"):
                return (True, input_data) if elements[0] == "present" else None

        frame = noise(rng, 20, 30, 3)
        hits, annotated = NoneOnMiss().assert_each(frame, ["present", "absent"])

        assert hits == [True, False]
        assert annotated is not None


class TestAssertEach:
    def _helper_with(self, tmp_path, templates):
        helper = make_helper()
        for name, image in templates.items():
            path = tmp_path / name
            cv2.imwrite(str(path), image)
            helper.templates.add_template(name, str(path))
        return helper

    def test_hits_are_reported_per_element_on_one_frame(self, rng, tmp_path):
        present = noise(rng, 16, 24, 3)
        absent = noise(rng, 16, 24, 3)
        helper = self._helper_with(tmp_path, {"present.png": present, "absent.png": absent})
        frame = frame_with(noise(rng, 140, 180, 3), present, [(30, 40)])

        hits, annotated = helper.assert_each(frame, ["present.png", "absent.png"])

        assert hits == [True, False]
        assert annotated is not None

    def test_the_frame_sift_features_are_derived_once_for_all_templates(self, rng, tmp_path):
        helper = self._helper_with(tmp_path, {
            f"missing{i}.png": noise(rng, 16, 24, 3) for i in range(3)
        })
        frame = noise(rng, 220, 280, 3)
        real_sift = cv2.SIFT_create()
        frame_shapes = []

        class CountingSift:
            def detectAndCompute(self, image, mask):
                frame_shapes.append(image.shape)
                return real_sift.detectAndCompute(image, mask)

        helper._get_sift = lambda: CountingSift()

        hits, _annotated = helper.assert_each(frame, ["missing0.png", "missing1.png", "missing2.png"])

        assert hits == [False, False, False]
        assert frame_shapes.count((220, 280)) == 1  # one frame derivation, not one per template
