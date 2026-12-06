"""Live visual assertions use registered templates and respect capture policy."""
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.visual_regression import write_new_png


def _verifier(tmp_path, captures):
    baseline = np.full((40, 40, 3), 200, dtype=np.uint8)
    path = tmp_path / "approved.png"
    write_new_png(path, baseline)
    verifier = Verifier.__new__(Verifier)
    verifier.session = SimpleNamespace(_template_resolver=Mock())
    verifier.session._template_resolver.get_template_path.side_effect = lambda name: str(path) if name == "approved.png" else None
    verifier.strategy_manager = Mock()
    verifier.strategy_manager.capture_screenshot.return_value = baseline.copy()
    verifier.capture_output_dir = str(tmp_path) if captures else None
    return verifier


@pytest.mark.parametrize("captures", [True, False])
def test_live_visual_pass_and_fail(tmp_path, captures):
    verifier = _verifier(tmp_path, captures)
    assert verifier.assert_visual_match("approved.png")
    verifier.strategy_manager.capture_screenshot.return_value[10:30, 10:30] = 100
    with pytest.raises(OpticsError) as caught:
        verifier.assert_visual_match("approved.png")
    assert caught.value.code == Code.E0401
    assert bool(list(tmp_path.glob("visual_diff_*.png"))) is captures


def test_live_visual_refuses_unregistered_path_before_capture(tmp_path):
    verifier = _verifier(tmp_path, False)
    with pytest.raises(OpticsError) as caught:
        verifier.assert_visual_match("../outside.png")
    assert caught.value.code == Code.E0403
    verifier.strategy_manager.capture_screenshot.assert_not_called()
