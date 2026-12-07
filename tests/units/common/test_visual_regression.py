"""Visual comparisons through the CLI, plus caller-array and tiled-score contracts."""
import json
import struct

import cv2
import numpy as np
import pytest
from skimage.metrics import structural_similarity

from optics_framework.common.visual_regression import compare_frames, write_new_png


def _screens():
    baseline = np.full((100, 120, 3), 240, dtype=np.uint8)
    baseline[65:85, 15:105] = (180, 85, 30)
    actual = baseline.copy()
    actual[65:85, 15:105] = (30, 85, 180)
    return baseline, actual


def test_ignored_regions_do_not_mutate_caller_arrays():
    baseline, actual = _screens()
    before, after = baseline.copy(), actual.copy()
    compare_frames(baseline, actual, ignore_regions="15:65:90:20")
    assert np.array_equal(baseline, before)
    assert np.array_equal(actual, after)


def test_tiled_similarity_matches_whole_image_across_tile_edges():
    rng = np.random.default_rng(42)
    baseline = rng.integers(0, 256, (513, 515, 3), dtype=np.uint8)
    actual = baseline.copy()
    actual[500:, 500:] = 0
    result, _ = compare_frames(baseline, actual)
    _, score_map = structural_similarity(cv2.cvtColor(baseline, cv2.COLOR_BGR2GRAY),
                                         cv2.cvtColor(actual, cv2.COLOR_BGR2GRAY), data_range=255, full=True)
    assert result.similarity == pytest.approx(score_map.mean(), abs=1e-10)


@pytest.mark.black_box
def test_visual_cli_approval_comparison_and_output_protection(tmp_path, cli):
    baseline, actual = _screens()
    source, approved, current, diff = [tmp_path / name for name in ("source.png", "approved.png", "current.png", "diff.png")]
    write_new_png(source, baseline)
    write_new_png(current, actual)
    approval = cli("visual", "approve", str(source), str(approved))
    assert approval.returncode == 0, approval.stderr
    original = approved.read_bytes()
    refusal = cli("visual", "approve", str(current), str(approved))
    assert refusal.returncode != 0
    assert approved.read_bytes() == original
    passed = cli("visual", "compare", str(approved), str(approved))
    assert passed.returncode == 0, passed.stderr
    result = json.loads(passed.stdout)
    assert result["passed"] is True
    assert result["similarity"] == pytest.approx(1)
    assert result["changed_fraction"] == 0
    failed = cli("visual", "compare", str(approved), str(current), "--diff", str(diff))
    assert failed.returncode == 1, failed.stderr
    result = json.loads(failed.stdout)
    assert result["passed"] is False
    assert result["changed_fraction"] == pytest.approx(0.15)
    mask = cv2.imread(str(diff))
    assert tuple(mask[70, 20]) == (0, 0, 255)
    assert not mask[0, 0].any()
    old_diff = diff.read_bytes()
    repeated = cli("visual", "compare", str(approved), str(approved), "--diff", str(diff))
    assert repeated.returncode != 0
    assert diff.read_bytes() == old_diff
    assert approved.read_bytes() == original


@pytest.mark.black_box
def test_visual_cli_mask_and_dimension_contract(tmp_path, cli):
    baseline, actual = _screens()
    expected, current = tmp_path / "baseline.png", tmp_path / "current.png"
    write_new_png(expected, baseline)
    write_new_png(current, actual)
    masked = cli("visual", "compare", str(expected), str(current), "--ignore-regions", "15:65:90:20")
    assert masked.returncode == 0, masked.stderr
    assert json.loads(masked.stdout)["changed_fraction"] == 0
    actual[0, 0] = 0
    changed = tmp_path / "changed.png"
    write_new_png(changed, actual)
    measured = cli("visual", "compare", str(expected), str(changed), "--ignore-regions", "15:65:90:20")
    assert json.loads(measured.stdout)["changed_fraction"] == pytest.approx(1 / 10200)
    smaller = tmp_path / "smaller.png"
    write_new_png(smaller, actual[:-1])
    diff = tmp_path / "diff.png"
    mismatch = cli("visual", "compare", str(expected), str(smaller), "--diff", str(diff))
    assert mismatch.returncode == 1, mismatch.stderr
    assert json.loads(mismatch.stdout)["similarity"] is None
    assert not diff.exists()


@pytest.mark.black_box
@pytest.mark.parametrize("option,value,reason", [
    ("--min-similarity", "nan", "min_similarity"),
    ("--max-changed-fraction", "1.1", "max_changed_fraction"),
    ("--pixel-tolerance", "-1", "pixel_tolerance"),
    ("--ignore-regions", "0:0:120:100", "entire image"),
    ("--ignore-regions", "0:0:121:100", "outside the image"),
    ("--ignore-regions", "bad", "Ignore regions"),
])
def test_visual_cli_rejects_invalid_settings(tmp_path, cli, option, value, reason):
    baseline, _ = _screens()
    image = tmp_path / "baseline.png"
    write_new_png(image, baseline)
    result = cli("visual", "compare", str(image), str(image), option, value)
    assert result.returncode != 0
    assert reason in result.stdout + result.stderr


@pytest.mark.black_box
def test_oversized_header_is_refused_before_decode(tmp_path, cli):
    image = tmp_path / "large.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 4000, 4000))
    result = cli("visual", "approve", str(image), str(tmp_path / "approved.png"))
    assert result.returncode != 0
    assert "8.4 million" in result.stdout + result.stderr
