"""A busy speculative OCR worker must leave other web lookups free to poll."""
import threading
from concurrent.futures import ThreadPoolExecutor

from optics_framework.common import ocr_probe


def test_other_probes_leave_no_frames_waiting_behind_a_busy_read(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    captured = []
    recognised = []

    def hold_read(_frame):
        started.set()
        release.wait(5)

    def capture():
        frame = object()
        captured.append(frame)
        return frame

    monkeypatch.setattr(ocr_probe, "HEAD_START_S", 0)
    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(ocr_probe, "_worker", worker)
        owner = ocr_probe.OcrProbe(object, hold_read)
        waiting = [ocr_probe.OcrProbe(capture, recognised.append) for _ in range(8)]
        try:
            assert owner.wait(0, 1) is False
            assert started.wait(5)
            owner.close()
            for probe in waiting:
                assert probe.wait(0, 1) is False
            for probe in waiting[1:]:
                probe.close()
            assert captured == []
        finally:
            release.set()
        worker.submit(lambda: None).result(timeout=5)

        waiting[0].wait(0, 1)
        worker.submit(lambda: None).result(timeout=5)
        assert len(captured) == 1
        assert recognised == captured


def test_a_capture_miss_leaves_the_worker_available_to_other_probes(monkeypatch):
    recognised = []
    frame = object()
    monkeypatch.setattr(ocr_probe, "HEAD_START_S", 0)
    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(ocr_probe, "_worker", worker)
        missing = ocr_probe.OcrProbe(lambda: None, recognised.append)
        following = ocr_probe.OcrProbe(lambda: frame, recognised.append)

        assert missing.wait(0, 1) is False
        following.wait(0, 1)

    assert recognised == [frame]
