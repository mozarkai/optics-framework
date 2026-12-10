import numpy as np
import pytest

from optics_framework.common import ocr_probe
from optics_framework.common.ocr_probe import OcrProbe, RecognitionInterval, ScreenHit

FRAME = np.zeros((10, 10, 3), dtype=np.uint8)
BOX = ((0, 0), (5, 5))


def test_recognition_interval_excludes_capture_queue_and_region_check(monkeypatch):
    clock = iter([0.0, 2.0, 2.0, 3.0, 5.5, 9.0])  # init, wait, capture, recognise start/end, region check
    monkeypatch.setattr(ocr_probe.time, "monotonic", lambda: next(clock))
    probe = OcrProbe(lambda: FRAME, lambda frame: ScreenHit(frame, (1, 1), BOX))
    assert probe.wait(pause=5.0, left=30.0)
    assert probe.hit.recognition == RecognitionInterval(3.0, 5.5)


@pytest.mark.parametrize(("started_at", "finished_at", "overlap"), [
    (0.0, 10.0, 2.5),
    (4.0, 10.0, 1.5),
    (0.0, 4.0, 1.0),
    (3.5, 4.5, 1.0),
    (6.0, 10.0, 0.0),
    (0.0, 2.0, 0.0),
])
def test_overlap_is_the_recognition_interval_inside_polling(started_at, finished_at, overlap):
    hit = ScreenHit(FRAME, (1, 1), BOX, recognition=RecognitionInterval(3.0, 5.5))
    assert hit.with_overlap(started_at, finished_at).overlap_s == overlap
