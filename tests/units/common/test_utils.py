from __future__ import annotations

import os

import numpy as np
import pytest

from optics_framework.common import utils


@pytest.mark.parametrize(
    "stamp",
    [
        "2026/09/22 16:51:50",
        "2026-09-22T16:51:50.397462+05:30",
        '2026-09-22 16:51:50<>:"\\|?*',
    ],
)
def test_capture_file_path_removes_windows_reserved_chars(tmp_path, stamp):
    path = utils._capture_file_path("test", str(tmp_path), "jpg", stamp)
    assert os.path.dirname(path) == str(tmp_path)
    assert not any(c in os.path.basename(path) for c in '<>:"/\\|?*')


def test_save_screenshot_writes_file_with_reserved_timestamp(tmp_path):
    img = np.zeros((10, 10, 3), dtype=np.uint8)
    utils.save_screenshot(img, "test", str(tmp_path), time_stamp="2026/09/22 16:51:50")
    files = list(tmp_path.iterdir())
    assert [f.name for f in files] == ["2026-09-22 16-51-50-test.jpg"]


def test_save_screenshot_warns_when_write_fails(tmp_path, monkeypatch):
    img = np.zeros((10, 10, 3), dtype=np.uint8)
    calls: list[str] = []

    def record_warning(msg, *args, **kwargs):
        calls.append(msg)

    monkeypatch.setattr(utils.internal_logger, "warning", record_warning)
    monkeypatch.setattr(utils.cv2, "imwrite", lambda *args, **kwargs: False)
    utils.save_screenshot(img, "test", str(tmp_path), time_stamp="2026-09-22 16:51:50")
    assert list(tmp_path.iterdir()) == []
    assert any("Could not write screenshot" in call for call in calls)
