import numpy as np

from optics_framework.common.utils import detect_change


def _frame(fill):
    return np.full((64, 64, 3), fill, dtype=np.uint8)


def test_identical_frames_are_not_a_change():
    assert not detect_change(_frame(120), _frame(120))


def test_different_frames_are_a_change():
    changed = _frame(120)
    changed[16:48, 16:48] = 255

    assert detect_change(_frame(120), changed)


def test_a_missing_frame_counts_as_a_change():
    assert detect_change(None, _frame(120))
    assert detect_change(_frame(120), None)
