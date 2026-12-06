"""Visual comparisons fail closed, preserve baselines and ignore only explicit regions."""
import argparse
import json

import cv2
import numpy as np
import pytest

from optics_framework.common.visual_regression import compare_frames, read_visual_image, write_new_png
from optics_framework.helper.visual import register


def _screens():
    baseline = np.full((100, 120, 3), 240, dtype=np.uint8)
    baseline[65:85, 15:105] = (180, 85, 30)
    actual = baseline.copy()
    actual[65:85, 15:105] = (30, 85, 180)
    return baseline, actual


def test_identical_images_pass():
    baseline, _ = _screens()
    result, diff = compare_frames(baseline, baseline)
    assert result.passed
    assert result.similarity == pytest.approx(1)
    assert result.changed_fraction == 0
    assert not diff.any()


def test_color_regression_fails_and_marks_exact_pixels():
    baseline, actual = _screens()
    result, diff = compare_frames(baseline, actual)
    assert not result.passed
    assert result.changed_fraction == pytest.approx(0.15)
    assert tuple(diff[70, 20]) == (0, 0, 255)
    assert not diff[0, 0].any()


def test_ignore_region_does_not_change_input_or_inflate_pixel_denominator():
    baseline, actual = _screens()
    original = actual.copy()
    result, diff = compare_frames(baseline, actual, ignore_regions="15:65:90:20")
    assert result.passed
    assert not diff.any()
    assert np.array_equal(actual, original)
    actual[0, 0] = (0, 0, 0)
    result, _ = compare_frames(baseline, actual, ignore_regions="15:65:90:20")
    assert result.changed_fraction == pytest.approx(1 / 10200)


def test_size_change_fails_without_rescaling():
    baseline, actual = _screens()
    result, diff = compare_frames(baseline, actual[:-1])
    assert not result.passed
    assert result.similarity is None
    assert diff is None


@pytest.mark.parametrize("kwargs", [
    {"min_similarity": "nan"}, {"max_changed_fraction": "1.1"}, {"pixel_tolerance": "-1"},
    {"ignore_regions": "0:0:120:100"}, {"ignore_regions": "0:0:121:100"}, {"ignore_regions": "bad"},
])
def test_invalid_comparison_settings(kwargs):
    baseline, actual = _screens()
    with pytest.raises(ValueError):
        compare_frames(baseline, actual, **kwargs)


def test_approval_and_comparison_commands(tmp_path, capsys):
    baseline, actual = _screens()
    source, approved, current, diff = [tmp_path / name for name in ("source.png", "approved.png", "current.png", "diff.png")]
    write_new_png(source, baseline)
    write_new_png(current, actual)
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers())
    args = parser.parse_args(["visual", "approve", str(source), str(approved)])
    args.func(args)
    capsys.readouterr()
    assert np.array_equal(read_visual_image(approved), baseline)
    with pytest.raises(ValueError):
        args.func(args)
    capsys.readouterr()
    args = parser.parse_args(["visual", "compare", str(approved), str(current), "--diff", str(diff)])
    with pytest.raises(SystemExit) as caught:
        args.func(args)
    assert caught.value.code == 1
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] is False
    assert cv2.imread(str(diff))[70, 20, 2] == 255
    assert np.array_equal(read_visual_image(approved), baseline)
