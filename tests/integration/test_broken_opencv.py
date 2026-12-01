"""A GUI OpenCV build that cannot load stops every command with the fix that removes it."""
import os
import subprocess  # nosec B404
import sys

import pytest

pytestmark = pytest.mark.black_box


def test_optics_doctor_with_a_gui_opencv_left_behind_names_the_uninstall(tmp_path):
    cv2 = tmp_path / "cv2"
    cv2.mkdir()
    (cv2 / "__init__.py").write_text(
        "raise ImportError('libxcb.so.1: cannot open shared object file: No such file or directory')\n")
    gui_build = tmp_path / "opencv_python-4.11.0.86.dist-info"
    gui_build.mkdir()
    (gui_build / "METADATA").write_text("Metadata-Version: 2.1\nName: opencv-python\nVersion: 4.11.0.86\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    result = subprocess.run(  # nosec B603
        [sys.executable, "-m", "optics_framework.helper.cli", "doctor"],
        capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 1
    assert "libxcb.so.1" in result.stderr
    assert "uninstall" in result.stderr
    assert "opencv-python-headless" in result.stderr
    assert "Reinstall the package and its dependencies" not in result.stderr
