import cv2
import numpy as np
import pytest

from optics_framework.common import utils


IMAGE = np.full((12, 16, 3), 200, dtype=np.uint8)
ISO_STAMP = "2026-09-22T16:51:50.397462+05:30"
RESERVED = set(r'<>:"/\|?*')


def _decoded(path):
    return cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)


@pytest.mark.parametrize("folder", ["run", "José", "परीक्षण"])
def test_a_screenshot_and_a_capture_land_in_a_folder_of_any_script(tmp_path, folder):
    output_dir = tmp_path / folder
    output_dir.mkdir()

    utils.save_screenshot(IMAGE, "Login button", str(output_dir), time_stamp=ISO_STAMP)
    capture = utils.save_capture_image(IMAGE, "step_1", str(output_dir))

    screenshot = next(output_dir.glob("*.jpg"))
    assert _decoded(screenshot).shape == IMAGE.shape
    assert capture == "step_1.png"
    assert _decoded(output_dir / capture).shape == IMAGE.shape


@pytest.mark.parametrize("time_stamp", [ISO_STAMP, r'a<b>c:d"e/f\g|h?i*j'])
def test_no_time_stamp_puts_a_reserved_character_in_the_file_name(tmp_path, time_stamp):
    utils.save_screenshot(IMAGE, "Login button", str(tmp_path), time_stamp=time_stamp)

    [saved] = tmp_path.iterdir()
    assert not RESERVED & set(saved.name)


def test_a_screenshot_that_is_not_written_is_reported_and_does_not_stop_the_run(tmp_path, internal_log):
    utils.save_screenshot(IMAGE, "Login button", str(tmp_path / "missing"), time_stamp=ISO_STAMP)

    [(level, message)] = [entry for entry in internal_log if entry[0] != "DEBUG"]
    assert level == "WARNING"
    assert "Login button" in message
