from unittest.mock import MagicMock

import numpy as np
import pytest

from optics_framework.common.strategies import XPathStrategy

pytestmark = pytest.mark.white_box


def _strategy(screenshot_strategies):
    manager = MagicMock()
    manager.annotate_assertions = True
    manager.screenshot_strategies = screenshot_strategies
    manager.capture_screenshot.side_effect = AssertionError("no screenshot source, so no capture should be tried")
    return XPathStrategy(MagicMock(), strategy_manager=manager), manager


def test_a_passing_assertion_with_no_screenshot_source_skips_the_annotated_frame():
    strategy, manager = _strategy(set())

    assert strategy._annotated_screen(["//nav"]) is None
    manager.capture_screenshot.assert_not_called()


def test_a_screenshot_source_still_annotates_the_frame():
    strategy, manager = _strategy({MagicMock()})
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    manager.capture_screenshot.side_effect = None
    manager.capture_screenshot.return_value = frame
    strategy.element_source.get_element_bboxes = None

    assert strategy._annotated_screen(["//nav"]) is not None
    manager.capture_screenshot.assert_called_once()
