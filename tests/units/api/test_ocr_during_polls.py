"""Press Element on text that only OCR can see, through a web source that polls for its element (#843).

Today the step waits out the web lookup's element timeout before OCR starts. With the probe, OCR reads the screen in
the lookup's idle polls, so the step costs about the head start, and a step the web lookup answers costs no OCR at all.
"""
from types import SimpleNamespace

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common import ocr_probe, poll_wait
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

    def __init__(self, phone, driver, busy=False):
        super().__init__(phone, driver)
        self.busy = busy

    def locate(self, element, index=None):
        deadline = poll_wait.time.monotonic() + TIMEOUT_S
        while True:
            found = super().locate(element, index)
            if found is not None or poll_wait.give_up(0.25, deadline):
                return found

    def capture(self):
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

    def build(*nodes, busy=False):
        phone = Phone(list(nodes))
        config = Config(execution_output_path=str(tmp_path))
        builder = PhoneBuilder(phone, config, ocr=True)
        driver = builder._driver.instances[0]
        builder._source = InstanceFallback([PollingSource(phone, driver, busy=busy)])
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
    assert len(web.reads) <= ocr_probe.MAX_READS + 1
