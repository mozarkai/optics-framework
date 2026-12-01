"""Press through the real Selenium poller with a local WebDriver stand-in and an OCR camera."""
from threading import get_ident
from time import sleep

import pytest

from optics_framework.common import screen_probe
from optics_framework.engines.elementsources.selenium_find_element import SeleniumFindElement
from tests.units.fakes import Node, Phone, PhoneCamera, PhoneDriver, phone_keywords, phone_screen


class WebPage:
    element_timeout_s = 2.0

    def __init__(self, phone):
        self.phone = phone
        self.owner = get_ident()
        self.reads = 0

    def require_webdriver(self):
        return self

    def find_elements(self, by, query):
        assert get_ident() == self.owner
        self.reads += 1
        return [node for node in self.phone.shown() if not node.ocr]


@pytest.mark.parametrize("canvas", [True, False], ids=["canvas-text", "immediate-dom-slow-click"])
def test_press_uses_one_source_and_taps_once(tmp_path, monkeypatch, canvas):
    monkeypatch.setattr(screen_probe, "HEAD_START_S", 0.01)
    phone = Phone([Node("Pay", (50, 60), ocr=canvas)])
    page = WebPage(phone)
    camera = PhoneCamera(phone, PhoneDriver(phone))
    manager = phone_screen(phone, sources=[SeleniumFindElement(page), camera], ocr=True)
    action = phone_keywords(phone, tmp_path).action_keyword
    action.strategy_manager = manager
    engine = manager.locator_factory.text_detection.active_instance
    read = engine.find_element
    read_threads = []

    def recognize(*args, **kwargs):
        read_threads.append(get_ident())
        return read(*args, **kwargs)

    monkeypatch.setattr(engine, "find_element", recognize)
    tap = phone.tap

    def slow_click(x, y):
        sleep(0.05)
        tap(x, y)

    monkeypatch.setattr(phone, "tap", slow_click)
    action.press_element("Pay")
    assert phone.taps == [(50, 60)]
    assert len(read_threads) == int(canvas)
    assert page.owner not in read_threads


def test_rejected_screen_match_can_resume_the_dom_lookup(monkeypatch):
    monkeypatch.setattr(screen_probe, "HEAD_START_S", 0)
    phone = Phone([Node("Pay", (50, 60), ocr=True)])
    page = WebPage(phone)
    manager = phone_screen(phone, sources=[SeleniumFindElement(page), PhoneCamera(phone, PhoneDriver(phone))], ocr=True)
    hits = manager.locate("Pay")
    try:
        assert next(hits).value == (50, 60)
        dom = Node("Pay", (20, 30))
        phone.app.append(dom)
        assert next(hits).value is dom
        assert list(hits) == []
    finally:
        hits.close()

def test_dom_can_act_while_recognition_is_running(tmp_path, monkeypatch):
    from threading import Event

    monkeypatch.setattr(screen_probe, "HEAD_START_S", 0)
    phone = Phone([Node("Pay", (20, 30))])
    page = WebPage(phone)
    reading, clicked, finished = Event(), Event(), Event()
    find = page.find_elements
    monkeypatch.setattr(page, "find_elements", lambda *args: find(*args) if reading.is_set() else [])
    manager = phone_screen(phone, sources=[SeleniumFindElement(page), PhoneCamera(phone, PhoneDriver(phone))], ocr=True)
    action = phone_keywords(phone, tmp_path).action_keyword
    action.strategy_manager = manager
    observed_click = []

    def recognize(*args, **kwargs):
        reading.set()
        observed_click.append(clicked.wait(timeout=3))
        finished.set()
        return None

    tap = phone.tap

    def click(x, y):
        tap(x, y)
        clicked.set()

    monkeypatch.setattr(manager.locator_factory.text_detection.active_instance, "find_element", recognize)
    monkeypatch.setattr(phone, "tap", click)
    action.press_element("Pay")
    assert phone.taps == [(20, 30)]
    assert finished.wait(3)
    assert observed_click == [True]

def test_keyword_returns_while_ocr_is_pending(tmp_path, monkeypatch):
    from threading import Event
    from time import perf_counter
    monkeypatch.setattr(screen_probe, "HEAD_START_S", 0)
    phone = Phone([Node("Pay", (20, 30))])
    page = WebPage(phone)
    started, release, finished = Event(), Event(), Event()
    find = page.find_elements
    monkeypatch.setattr(page, "find_elements", lambda *args: find(*args) if started.is_set() else [])
    manager = phone_screen(phone, sources=[SeleniumFindElement(page), PhoneCamera(phone, PhoneDriver(phone))], ocr=True)
    action = phone_keywords(phone, tmp_path).action_keyword
    action.strategy_manager = manager
    def recognize(*args, **kwargs):
        started.set()
        release.wait(3)
        finished.set()
        return None
    monkeypatch.setattr(manager.locator_factory.text_detection.active_instance, "find_element", recognize)
    try:
        before = perf_counter()
        action.press_element("Pay")
        assert perf_counter() - before < 1.5
        assert not finished.is_set()
        assert phone.taps == [(20, 30)]
    finally:
        release.set()
        assert finished.wait(4)


def test_moving_target_is_recaptured_before_click(tmp_path, monkeypatch):
    monkeypatch.setattr(screen_probe, "HEAD_START_S", 0)
    target = Node("Pay", (20, 30), ocr=True)
    phone = Phone([target])
    manager = phone_screen(phone, sources=[SeleniumFindElement(WebPage(phone)), PhoneCamera(phone, PhoneDriver(phone))], ocr=True)
    action = phone_keywords(phone, tmp_path).action_keyword
    action.strategy_manager = manager
    calls = []
    def recognize(*args, **kwargs):
        point = target.at
        calls.append(point)
        target.at = (70, 80)
        return True, point, None
    monkeypatch.setattr(manager.locator_factory.text_detection.active_instance, "find_element", recognize)
    action.press_element("Pay")
    assert phone.taps == [(70, 80)]
    assert len(calls) >= 2


def test_pending_worker_bounds_submissions_and_serializes_engine_reads():
    from threading import Event, Thread
    from optics_framework.common.text_interface import TextInterface
    entered, release, done = Event(), Event(), Event()
    class Reader(TextInterface):
        def detect_text(self, frame):
            entered.set()
            release.wait(3)
            return "", []
    reader = Reader()
    future = screen_probe._submit(lambda: reader.detect_text(None))
    try:
        assert entered.wait(2)
        assert all(screen_probe._submit(lambda: None) is None for _ in range(20))
        waiter = Thread(target=lambda: (reader.detect_text(None), done.set()))
        waiter.start()
        assert not done.wait(0.1)
    finally:
        release.set()
        assert future.result(3) == ("", [])
        waiter.join(3)
    assert done.is_set()
