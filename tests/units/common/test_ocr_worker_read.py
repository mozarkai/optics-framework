"""TextDetectionStrategy.read on the OCR worker: it must not change state the caller's thread shares."""
import numpy as np
import pytest

from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.strategies import TextDetectionStrategy
from optics_framework.common.text_interface import TextInterface

pytestmark = pytest.mark.white_box


class Broken(TextInterface):
    def detect_text(self, input_data):
        raise RuntimeError("this engine fell over")


class Reads(TextInterface):
    def detect_text(self, input_data):
        return "Pay", [([(10, 10), (40, 10), (40, 20), (10, 20)], "Pay", 0.9)]


def test_a_worker_read_that_fails_over_leaves_the_shared_fallback_as_it_was():
    first, second = Broken(), Reads()
    engines = InstanceFallback([first, second])
    ocr = TextDetectionStrategy(element_source=None, text_detection=engines, strategy_manager=None)

    hit = ocr.read(np.zeros((40, 60, 3), dtype=np.uint8), "Pay", 0, on_worker=True)

    assert hit is not None
    assert engines.current_instance is first
