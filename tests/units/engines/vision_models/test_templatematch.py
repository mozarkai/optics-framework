import os

import cv2
import numpy as np
import pytest

import optics_framework.engines.vision_models.image_models.templatematch as tm_mod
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


class TestTemplateCache:
    def test_repeated_find_element_reuses_cached_template(self, rng, tmp_path, monkeypatch):
        template = noise(rng, 20, 28, 3)
        path = tmp_path / "btn.png"
        cv2.imwrite(str(path), template)
        helper = make_helper()
        helper.templates.add_template("btn.png", str(path))

        frame = frame_with(noise(rng, 140, 180, 3), template, [(30, 50)])
        load_calls = 0
        orig_load = tm_mod.load_template

        def counted_load(element, template_data=None):
            nonlocal load_calls
            load_calls += 1
            return orig_load(element, template_data)

        monkeypatch.setattr(tm_mod, "load_template", counted_load)

        first = helper.find_element(frame, "btn.png")
        second = helper.find_element(frame, "btn.png")

        assert first == second
        assert load_calls == 1

    def test_repeated_sift_fallback_reuses_template_features(self, rng, tmp_path):
        small = np.random.default_rng(7).integers(40, 240, (7, 10), dtype=np.uint8)
        template = cv2.cvtColor(
            cv2.resize(small, (60, 42), interpolation=cv2.INTER_NEAREST),
            cv2.COLOR_GRAY2BGR,
        )
        path = tmp_path / "btn.png"
        cv2.imwrite(str(path), template)
        helper = make_helper()
        helper.templates.add_template("btn.png", str(path))

        frame = noise(rng, 220, 280, 3)
        scaled = cv2.resize(template, (120, 84), interpolation=cv2.INTER_LINEAR)
        frame_with(frame, scaled, [(60, 80)])

        sift = helper._get_sift()
        orig_detect = sift.detectAndCompute
        detect_calls = 0

        class CountingSift:
            def detectAndCompute(self, img, mask):
                nonlocal detect_calls
                detect_calls += 1
                return orig_detect(img, mask)

        helper._sift = CountingSift()

        helper.find_element(frame, "btn.png")
        helper.find_element(frame, "btn.png")

        # Call 1 runs SIFT on frame + template (2); call 2 runs SIFT on frame only (1).
        assert detect_calls == 3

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

        cv2.imwrite(str(path), tpl_b)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        frame_b = frame_with(noise(rng, 140, 180, 3), tpl_b, [(70, 90)])
        expected_center = (90 + 16, 70 + 12) if change_size else (90 + 14, 70 + 10)
        assert helper.find_element(frame_b, "btn.bmp")[1] == expected_center

    def test_template_cache_evicts_least_recently_used(self, rng, tmp_path, monkeypatch):
        helper = make_helper(template_cache_size=2)
        frame = noise(rng, 120, 140, 3)

        for name, pos in [("a.png", (10, 10)), ("b.png", (10, 50)), ("c.png", (60, 10))]:
            tpl = noise(rng, 16, 20, 3)
            path = tmp_path / name
            cv2.imwrite(str(path), tpl)
            helper.templates.add_template(name, str(path))
            frame_with(frame, tpl, [pos])

        loads: dict[str, int] = {}
        orig_load = tm_mod.load_template

        def counted_load(element, template_data=None):
            loads[element] = loads.get(element, 0) + 1
            return orig_load(element, template_data)

        monkeypatch.setattr(tm_mod, "load_template", counted_load)

        helper.find_element(frame, "a.png")
        helper.find_element(frame, "b.png")
        helper.find_element(frame, "a.png")  # Refresh a.png so b.png is now LRU.
        helper.find_element(frame, "c.png")

        helper.find_element(frame, "a.png")
        assert loads["a.png"] == 1  # Still cached.

        helper.find_element(frame, "b.png")
        assert loads["b.png"] == 2  # Evicted and reloaded.

    def test_template_cache_enforces_byte_budget(self, rng, tmp_path, monkeypatch):
        # 20x20x3 BGR template = 1200 bytes (+ 400 bytes gray = 1600 bytes).
        # Budget of 2000 bytes holds one template, evicts on a second, and skips oversized ones.
        helper = make_helper(template_cache_size=64, template_cache_bytes=2000)
        frame = noise(rng, 140, 180, 3)

        for name, pos, shape in [
            ("a.png", (10, 10), (20, 20, 3)),
            ("b.png", (10, 60), (20, 20, 3)),
            ("grows.png", (60, 60), (24, 24, 3)),  # 1728 BGR -> 2304 w/ gray (> 2000)
            ("huge.png", (60, 10), (30, 30, 3)),  # 2700 BGR bytes > 2000 budget
        ]:
            tpl = noise(rng, *shape)
            path = tmp_path / name
            cv2.imwrite(str(path), tpl)
            helper.templates.add_template(name, str(path))
            frame_with(frame, tpl, [pos])

        loads: dict[str, int] = {}
        orig_load = tm_mod.load_template

        def counted_load(element, template_data=None):
            loads[element] = loads.get(element, 0) + 1
            return orig_load(element, template_data)

        monkeypatch.setattr(tm_mod, "load_template", counted_load)

        helper.find_element(frame, "a.png")
        helper.find_element(frame, "b.png")  # Exceeds byte budget -> evicts a.png.
        helper.find_element(frame, "huge.png")  # Oversized -> skipped, keeps b.png cached.

        helper.find_element(frame, "b.png")
        assert loads["b.png"] == 1  # Still cached.

        helper.find_element(frame, "a.png")
        assert loads["a.png"] == 2  # Evicted by byte budget.

        helper.find_element(frame, "huge.png")
        assert loads["huge.png"] == 2  # Never cached.

        # 1728 BGR bytes fits initially, then grows to 2304 bytes with gray and is reconciled.
        assert helper.find_element(frame, "grows.png") is not None
        helper.find_element(frame, "grows.png")
        assert loads["grows.png"] == 2
