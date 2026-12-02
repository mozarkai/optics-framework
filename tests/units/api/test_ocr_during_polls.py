"""Press Element on text that only OCR can see, through a web source that polls for its element (#843).

Today the step waits out the web lookup's element timeout before OCR starts. With the probe, OCR reads the screen in
the lookup's idle polls, so the step costs about the head start, and a step the web lookup answers costs no OCR at all.
"""
from types import SimpleNamespace

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common import ocr_probe, poll_wait, strategies
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData, ModuleData
from tests.units.fakes import Node, Phone, PhoneBuilder, PhoneOCR, PhoneSource

pytestmark = pytest.mark.white_box

PAY = (60, 80)
TIMEOUT_S = 10.0


class PollingSource(PhoneSource):
    """A web page's find-element source: it polls for its element until the element timeout, like Playwright's."""

    polls_for_element = True

    def __init__(self, phone, driver, busy=False, dom_from=0.0, capture_errors=()):
        super().__init__(phone, driver)
        self.busy, self.dom_from, self.capture_errors = busy, dom_from, list(capture_errors)

    def locate(self, element, index=None):
        deadline = poll_wait.time.monotonic() + TIMEOUT_S
        while True:
            found = super().locate(element, index) if poll_wait.time.now >= self.dom_from else None
            if found is not None or poll_wait.give_up(0.25, deadline):
                return found

    def capture(self):
        if self.capture_errors and poll_wait.time.now >= ocr_probe.HEAD_START_S:  # the probe's capture, not the step's
            raise self.capture_errors.pop(0)
        frame = super().capture()
        if self.busy:  # a spinner in the corner: no two frames are equal
            frame[2:12, 2:12] = self.phone.captures % 255
        return frame


@pytest.fixture
def web(tmp_path, fake_time, monkeypatch):
    monkeypatch.setattr(poll_wait, "time", fake_time)
    monkeypatch.setattr(ocr_probe, "time", fake_time)
    reads = []
    detect = PhoneOCR.detect_text

    def counted(self, frame):
        reads.append(fake_time.now)
        return detect(self, frame)

    monkeypatch.setattr(PhoneOCR, "detect_text", counted)

    def build(*nodes, extra_sources=(), remote=False, polling_cls=None, setting=True, **polling):
        phone = Phone(list(nodes))
        config = Config(execution_output_path=str(tmp_path), ocr_while_waiting=setting)
        builder = PhoneBuilder(phone, config, ocr=True)
        builder._ocr.instances[0].runs_locally = not remote
        driver = builder._driver.instances[0]
        driver.event_sdk = SimpleNamespace(config_handler=ConfigHandler(config))  # where a source reads its session's config
        poller = (polling_cls or PollingSource)(phone, driver, **polling)
        builder._source = InstanceFallback([poller, *(make(phone, driver) for make in extra_sources)])
        session = SimpleNamespace(optics=builder, modules=ModuleData(modules={}), elements=ElementData(),
                                  config_handler=ConfigHandler(config))
        return phone, build_keywords(session).action_keyword

    return SimpleNamespace(build=build, clock=fake_time, reads=reads)


def test_text_only_ocr_sees_is_pressed_without_waiting_out_the_lookup(web):
    phone, action = web.build(Node("Pay", PAY, ocr=True))

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.clock.now < ocr_probe.HEAD_START_S + 1


def test_a_spinner_elsewhere_on_the_page_keeps_the_gain(web):
    phone, action = web.build(Node("Pay", PAY, ocr=True), busy=True)

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.clock.now < ocr_probe.HEAD_START_S + 1


def test_a_text_the_web_lookup_finds_at_once_costs_no_ocr(web):
    phone, action = web.build(Node("Pay", PAY))

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.reads == []


def test_a_text_that_never_shows_reads_a_bounded_number_of_times(web):
    phone, action = web.build(Node("Menu", (10, 10)))

    with pytest.raises(OpticsError) as missed:
        action.press_element("Pay")

    assert missed.value.code == Code.E0201
    assert phone.taps == []
    assert len(web.reads) == ocr_probe.MAX_READS + 1  # the probe's reads, then the ladder's own


def test_a_failed_screenshot_during_the_polls_does_not_end_the_web_lookup(web, monkeypatch):
    phone, action = web.build(Node("Pay", PAY), dom_from=3.0, capture_errors=[RuntimeError("screenshot failed")])
    monkeypatch.setattr(PhoneOCR, "detect_text", lambda self, frame: ("", []))  # only the DOM can find it, at 3 s

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.clock.now >= 3.0


def test_a_session_that_ends_during_the_polls_stops_the_step_without_waiting_for_the_read(web, monkeypatch):
    import threading
    import time as real_time

    release = threading.Event()
    detect = PhoneOCR.detect_text

    def held(self, frame):
        release.wait(5)  # the OCR read is still running when the session ends
        return detect(self, frame)

    monkeypatch.setattr(PhoneOCR, "detect_text", held)

    class EndingSource(PollingSource):
        def locate(self, element, index=None):
            deadline = poll_wait.time.monotonic() + TIMEOUT_S
            while not poll_wait.give_up(0.25, deadline):
                if self.phone.captures >= 2:  # the step's screenshot, then the probe's: its read is now running
                    self.captures_at_end = self.phone.captures
                    raise OpticsError(Code.E0106, "the session ended")
            return None

    phone, action = web.build(Node("Pay", PAY, ocr=True), polling_cls=EndingSource)
    source = action.strategy_manager.locator_strategies[0].element_source
    started = real_time.monotonic()
    try:
        with pytest.raises(OpticsError) as caught:
            action.press_element("Pay")
        waited = real_time.monotonic() - started
    finally:
        release.set()

    assert caught.value.code == Code.E0106
    assert waited < 2.0  # not FINISH_WAIT_S
    assert phone.captures == source.captures_at_end  # no screenshot of a dead session
    assert phone.taps == []


class FindOnlySource(PollingSource):
    """Playwright's find-element source: it polls, but takes no screenshots (OCR runs on a later source)."""

    def capture(self):
        raise NotImplementedError


class PageSource(PhoneSource):
    """A page-source lookup that answers at once and finds ``Pay``; it also captures, so OCR runs on it."""

    def locate(self, element, index=None):
        return Node("Pay", PAY)


def test_after_a_failed_act_the_screen_is_read_again(web):
    phone, action = web.build(Node("Pay", PAY, ocr=True), polling_cls=FindOnlySource, extra_sources=[PageSource],
                              dom_from=TIMEOUT_S * 2)
    taps = phone.tap
    failures = [RuntimeError("the page moved under the press")]

    def tap(x, y):
        if failures:
            phone.taps.append((x, y))
            raise failures.pop()
        return taps(x, y)

    phone.tap = tap

    action.press_element("Pay")

    assert phone.taps == [PAY, PAY]
    assert len(web.reads) == 2  # the probe's read during the polls, then a fresh read after the failed act


def test_a_cloud_ocr_engine_is_not_read_speculatively(web):
    phone, action = web.build(Node("Pay", PAY, ocr=True), remote=True)

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.reads == [pytest.approx(TIMEOUT_S, abs=0.1)]


def test_a_lookup_that_scrolls_before_ocr_is_used_makes_ocr_read_again(web):
    moved = (60, 30)

    class ScrollingPageSource(PhoneSource):  # scrolls the text to a new place, then finds nothing
        def locate(self, element, index=None):
            self.phone.app = [Node("Pay", moved, ocr=True)]
            return None

    phone, action = web.build(Node("Pay", PAY, ocr=True), polling_cls=FindOnlySource,
                              extra_sources=[ScrollingPageSource], dom_from=TIMEOUT_S * 2)

    action.press_element("Pay")

    assert phone.taps == [moved]


def test_with_the_setting_off_the_step_waits_out_the_lookup_as_before(web, monkeypatch):
    def no_probe(*args, **kwargs):
        raise AssertionError("an OCR probe was started with ocr_while_waiting off")

    monkeypatch.setattr(strategies, "OcrProbe", no_probe)
    phone, action = web.build(Node("Pay", PAY, ocr=True), setting=False)

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert web.clock.now >= TIMEOUT_S
    assert web.reads == [pytest.approx(TIMEOUT_S, abs=0.1)]  # only the ladder's own read, after the timeout


def test_a_failed_recheck_screenshot_falls_back_to_a_normal_read_not_a_lost_session(web):
    class FlakyScreen(PhoneSource):  # the page-source lookup's source, which OCR also reads
        captures = 0

        def locate(self, element, index=None):
            return None

        def capture(self):
            FlakyScreen.captures += 1
            if FlakyScreen.captures == 4:  # the step's, the probe's read, the probe's check, then the re-check
                raise OpticsError(Code.E0106, "Target page, context or browser has been closed")
            return super().capture()

    phone, action = web.build(Node("Pay", PAY, ocr=True), polling_cls=FindOnlySource, extra_sources=[FlakyScreen],
                              dom_from=TIMEOUT_S * 2)

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert FlakyScreen.captures == 5  # the ladder read the screen again
