from pathlib import Path

import numpy as np

from optics_framework.common import utils


def test_capture_files_sanitize_timestamps_and_report_screenshot_write_failures(tmp_path, monkeypatch, internal_log):
    output_dir = tmp_path / "captures"
    output_dir.mkdir()
    image = np.zeros((2, 2, 3), dtype=np.uint8)
    timestamp = f"{utils.get_timestamp()}/unsafe"

    saved = utils.save_screenshot(image, "capture", str(output_dir), timestamp)

    assert saved is not None
    saved_path = Path(saved)
    assert saved_path.is_file()
    assert saved_path.resolve().is_relative_to(output_dir.resolve())

    page_source = "<hierarchy/>"
    utils.save_page_source_file(page_source, "page", str(output_dir), timestamp)
    page_file = next(output_dir.glob("*-page.xml"), None)
    assert page_file is not None
    assert page_file.read_text(encoding="utf-8") == page_source

    monkeypatch.setattr(utils.cv2, "imwrite", lambda *_args: False)
    assert utils.save_screenshot(image, "capture", str(output_dir), utils.get_timestamp()) is None
    assert any(level == "WARNING" and "Could not save screenshot to file" in message for level, message in internal_log)

    def fail_write(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(utils.cv2, "imwrite", fail_write)
    assert utils.save_screenshot(image, "capture", str(output_dir), utils.get_timestamp()) is None
    assert any(level == "WARNING" and "disk full" in message for level, message in internal_log)
