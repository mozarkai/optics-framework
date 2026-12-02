"""OCR in a web lookup's idle polls: one read at a time off the caller's thread, kept only if its box still shows the same."""
import numpy as np
import pytest

from optics_framework.common import ocr_probe
from optics_framework.common.ocr_probe import OcrProbe, ScreenHit, region_unchanged
from tests.units.fakes import FakeTime

pytestmark = pytest.mark.white_box

BOX = ((40, 40), (80, 60))


def _frame(fill=255):
    return np.full((100, 100, 3), fill, dtype=np.uint8)


def _with_text(frame):
    frame[45:55, 45:75] = 0
    return frame


class TestRegionUnchanged:
    def test_a_moving_pixel_outside_the_box_keeps_the_hit(self):
        old, new = _with_text(_frame()), _with_text(_frame())
        new[5:15, 5:15] = 0  # a spinner in the corner

        assert region_unchanged(old, new, BOX)

    def test_a_changed_box_drops_the_hit(self):
        assert not region_unchanged(_with_text(_frame()), _frame(), BOX)

    def test_a_box_at_the_frame_edge_is_clamped(self):
        assert region_unchanged(_frame(), _frame(), ((90, 90), (120, 130)))

    def test_frames_of_different_sizes_drop_the_hit(self):
        assert not region_unchanged(_frame(), np.full((50, 50, 3), 255, dtype=np.uint8), BOX)


@pytest.fixture
def clock(monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(ocr_probe, "time", fake)
    return fake


class Screen:
    """Frames to capture in turn (the last one repeats) and a recogniser that finds the text on a dark box."""

    def __init__(self, *frames):
        self.frames, self.captures, self.reads = list(frames), 0, 0

    def capture(self):
        self.captures += 1
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    def recognise(self, frame):
        self.reads += 1
        return ScreenHit(frame, (60, 50), BOX) if frame[50, 60, 0] == 0 else None


def _wait_until_given_up(probe, polls=100, left=60.0):
    for poll in range(polls):
        if probe.wait(0.25, left):
            return poll
    return None


def test_no_read_before_the_head_start(clock):
    screen = Screen(_with_text(_frame()))
    probe = OcrProbe(screen.capture, screen.recognise)

    assert not probe.wait(0.25, 60.0)
    assert screen.captures == 0


def test_a_hit_whose_box_is_unchanged_ends_the_lookup(clock):
    screen = Screen(_with_text(_frame()))
    probe = OcrProbe(screen.capture, screen.recognise)

    poll = _wait_until_given_up(probe)
    probe.close()

    assert poll is not None
    assert clock.now < ocr_probe.HEAD_START_S + 1
    assert probe.hit.point == (60, 50)


def test_a_spinner_elsewhere_does_not_drop_the_hit(clock):
    busy = _with_text(_frame())
    busy[5:15, 5:15] = 0
    screen = Screen(_with_text(_frame()), busy)
    probe = OcrProbe(screen.capture, screen.recognise)

    assert _wait_until_given_up(probe) is not None
    probe.close()


def test_a_hit_whose_box_changed_is_dropped_and_read_again(clock):
    screen = Screen(_with_text(_frame()), _frame(), _with_text(_frame()))
    probe = OcrProbe(screen.capture, screen.recognise)

    assert _wait_until_given_up(probe) is not None
    probe.close()

    assert screen.reads == 2


def test_reads_stop_at_the_cap_when_the_text_never_shows(clock):
    screen = Screen(_frame())
    probe = OcrProbe(screen.capture, screen.recognise)

    assert _wait_until_given_up(probe, polls=200) is None
    probe.close()

    assert screen.reads == ocr_probe.MAX_READS
    assert probe.hit is None


def test_a_recogniser_that_fails_is_a_miss(clock):
    def broken(frame):
        raise ValueError("the engine fell over")

    screen = Screen(_with_text(_frame()))
    probe = OcrProbe(screen.capture, broken)

    assert _wait_until_given_up(probe, polls=200) is None
    probe.close()
    assert probe.hit is None


def test_every_probe_reads_on_the_same_worker_thread(clock):
    import threading

    threads = []

    def recognise(frame):
        threads.append(threading.get_ident())
        return ScreenHit(frame, (60, 50), BOX)

    for _ in range(3):
        probe = OcrProbe(lambda: _with_text(_frame()), recognise)
        assert _wait_until_given_up(probe) is not None
        probe.close()

    assert len(threads) == 3
    assert len(set(threads)) == 1


def test_a_capture_that_fails_is_a_miss_not_an_error(clock):
    screen = Screen(_with_text(_frame()))
    failures = [RuntimeError("screenshot failed once")]

    def flaky():
        if failures:
            raise failures.pop()
        return screen.capture()

    probe = OcrProbe(flaky, screen.recognise)

    assert _wait_until_given_up(probe) is not None
    probe.close()


def test_a_capture_that_finds_the_session_dead_is_a_miss_the_web_poll_reports_it(clock):
    from optics_framework.common.error import Code, OpticsError

    def dead():  # also what a popup tab that closes mid-screenshot looks like to Playwright
        raise OpticsError(Code.E0106, "the session ended")

    probe = OcrProbe(dead, Screen(_frame()).recognise)

    assert _wait_until_given_up(probe) is None
    probe.close()
    assert probe.hit is None


def test_an_unexpected_fault_in_the_probe_never_ends_the_web_lookup(clock, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the worker is gone")

    monkeypatch.setattr(ocr_probe._worker, "submit", broken)
    screen = Screen(_with_text(_frame()))
    probe = OcrProbe(screen.capture, screen.recognise)

    assert _wait_until_given_up(probe) is None
    probe.close()


def test_an_error_the_engine_logs_on_the_worker_is_not_the_steps_error(clock):
    from optics_framework.common import keyword_outcome
    from optics_framework.common.logging_config import internal_logger

    screen = Screen(_with_text(_frame()))

    def logs_then_reads(frame):
        internal_logger.error("Error calling 'detect_text' on the first engine: it fell over")
        return screen.recognise(frame)

    with keyword_outcome.capture() as outcome:
        probe = OcrProbe(screen.capture, logs_then_reads)
        assert _wait_until_given_up(probe) is not None
        probe.close()

    assert outcome.errors == []


def test_no_read_starts_when_the_lookup_ends_before_it_could_finish(clock):
    screen = Screen(_frame())

    def slow(frame):
        clock.now += 2.0  # this engine takes two seconds a read
        return screen.recognise(frame)

    probe = OcrProbe(screen.capture, slow)
    while screen.reads == 0:  # the read's (empty) result is taken in the same wait
        probe.wait(0.25, 60.0)
    reads = screen.reads

    for _ in range(40):
        probe.wait(0.25, 1.0)  # one second left: a two-second read cannot finish in time
    probe.close()

    assert reads == 1
    assert screen.reads == reads


def test_a_read_still_running_when_the_lookup_ends_is_finished_and_kept(clock):
    import threading

    release = threading.Event()
    screen = Screen(_with_text(_frame()))

    def held(frame):
        release.wait(5)
        return screen.recognise(frame)

    probe = OcrProbe(screen.capture, held)
    while screen.captures == 0:
        probe.wait(0.25, 60.0)
    assert probe.hit is None

    release.set()
    probe.finish()

    assert probe.hit is not None
