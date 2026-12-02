"""StrategyManager.locate in race mode: lookups that can run at once start together, and the first find acts."""
import threading

import pytest
from pydantic import ValidationError

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
import optics_framework.common.strategies as strategies
from optics_framework.common.strategies import StrategyManager
from tests.units.fakes import Node, Phone, PhoneCamera, PhoneDriver, PhoneOCR, PhoneSource, SessionGone, phone_keywords

WAIT_S = 5


class GatedSource(PhoneSource):
    """A native lookup that waits at ``gate``, as an implicit wait in the app does."""

    def __init__(self, phone, driver, gate):
        super().__init__(phone, driver)
        self.gate, self.calls = gate, 0

    def locate(self, element, index=None):
        self.calls += 1
        self.gate.wait(WAIT_S)
        return super().locate(element, index)


class MovingSource(GatedSource):
    LOOKUP_MOVES_SCREEN = True


class TreeOnly(GatedSource):
    """A native source that takes no screenshot, so OCR does not read through it."""

    def capture(self):
        raise NotImplementedError


class CountedSource(GatedSource):
    """A native source that counts how many of its lookups run at the same time."""

    def __init__(self, phone, driver, gate):
        super().__init__(phone, driver, gate)
        self.guard, self.active, self.most, self.entered = threading.Lock(), 0, 0, threading.Event()

    def locate(self, element, index=None):
        with self.guard:
            self.active += 1
            self.most = max(self.most, self.active)
        self.entered.set()
        try:
            return super().locate(element, index)
        finally:
            with self.guard:
                self.active -= 1


class AlwaysThere(PhoneSource):
    """A native source whose tree holds the element even while the screen is still drawing."""

    def locate(self, element, index=None):
        self.phone.lookups.append(element)
        return self.phone.app[0]


class DeadCapture(PhoneSource):
    """A camera whose session has ended."""

    def locate(self, element, index=None):
        raise NotImplementedError

    def capture(self):
        raise SessionGone("the session was ended by the server")


class GatedOCR(PhoneOCR):
    """An OCR read that waits at ``gate``, as a slow model does."""

    def __init__(self, phone, gate):
        super().__init__(phone)
        self.gate, self.calls = gate, 0

    def detect_text(self, input_data):
        self.calls += 1
        self.gate.wait(WAIT_S)
        return super().detect_text(input_data)


@pytest.fixture
def gates():
    made = []

    def gate(is_open=False):
        event = threading.Event()
        if is_open:
            event.set()
        made.append(event)
        return event

    yield gate
    for event in made:
        event.set()


def screen(sources, ocr=None, mode="race"):
    return StrategyManager(InstanceFallback(sources), InstanceFallback([ocr]) if ocr else None, None, locate_mode=mode)


def kinds(results):
    return [type(result.strategy).__name__ for result in results]


def submit():
    return Phone([Node("Submit", (50, 50))])


class TestRace:
    def test_ocr_acts_first_while_the_native_lookup_still_waits(self, gates):
        phone, native = submit(), gates()
        source = GatedSource(phone, PhoneDriver(phone), native)
        results = screen([source], PhoneOCR(phone)).locate("Submit")
        assert kinds([next(results)]) == ["TextDetectionStrategy"]
        native.set()
        assert kinds(results) == ["TextElementStrategy"]

    def test_ordered_mode_still_asks_the_native_lookup_first(self, gates):
        phone = submit()
        ocr = GatedOCR(phone, gates())
        results = screen([PhoneSource(phone, PhoneDriver(phone))], ocr, mode="ordered").locate("Submit")
        assert (kinds([next(results)]), ocr.calls) == (["TextElementStrategy"], 0)

    def test_a_vision_result_reads_a_new_frame_after_the_first_act(self, gates):
        phone, slow = submit(), gates()
        results = screen([PhoneSource(phone, PhoneDriver(phone))], GatedOCR(phone, slow)).locate("Submit")
        assert kinds([next(results)]) == ["TextElementStrategy"]
        raced = phone.captures
        slow.set()
        assert (kinds(results), phone.captures) == (["TextDetectionStrategy"], raced + 1)

    def test_two_drivers_race_each_other(self, gates):
        phone = submit()
        slow = GatedSource(phone, PhoneDriver(phone), gates())
        fast = GatedSource(phone, PhoneDriver(phone), gates(is_open=True))
        result = next(screen([slow, fast]).locate("Submit"))
        assert result.strategy.element_source is fast

    def test_lookups_on_one_driver_wait_for_each_other(self, gates):
        phone, native = submit(), gates()
        driver = PhoneDriver(phone)
        first, second = GatedSource(phone, driver, native), GatedSource(phone, driver, gates(is_open=True))
        results = screen([first, second], PhoneOCR(phone)).locate("Submit")
        assert kinds([next(results)]) == ["TextDetectionStrategy"]
        assert second.calls == 0
        native.set()
        assert [r.strategy.element_source for r in results if type(r.strategy).__name__ == "TextElementStrategy"] == [first, second]

    def test_a_lookup_that_moves_the_screen_turns_the_race_off(self, gates):
        phone = submit()
        ocr = GatedOCR(phone, gates())
        source = MovingSource(phone, PhoneDriver(phone), gates(is_open=True))
        results = screen([source], ocr).locate("Submit")
        assert (kinds([next(results)]), ocr.calls) == (["TextElementStrategy"], 0)

    def test_a_dead_session_stops_the_race_at_once(self, gates):
        phone = submit()
        phone.gone = True
        results = screen([PhoneSource(phone, PhoneDriver(phone))], GatedOCR(phone, gates())).locate("Submit")
        with pytest.raises(OpticsError) as caught:
            next(results)
        assert caught.value.code == Code.E0106

    def test_a_lookup_that_lost_the_race_holds_its_driver_until_it_ends(self, gates, monkeypatch):
        phone, slow, waiting = submit(), gates(), threading.Event()
        source = CountedSource(phone, PhoneDriver(phone), slow)
        manager = screen([source], PhoneOCR(phone))
        results = manager.locate("Submit")
        assert kinds([next(results)]) == ["TextDetectionStrategy"]
        results.close()
        assert source.entered.wait(WAIT_S)
        lease = strategies._lease

        def signalled(strategy):
            held = lease(strategy)
            if threading.current_thread() is not threading.main_thread():
                waiting.set()
            return held

        monkeypatch.setattr(strategies, "_lease", signalled)
        second = threading.Thread(target=lambda: list(manager.locate("Submit", race=False)))
        second.start()
        assert waiting.wait(WAIT_S)
        second.join(0.2)
        assert (second.is_alive(), source.calls) == (True, 1)
        slow.set()
        second.join(WAIT_S)
        assert (source.calls, source.most) == (2, 1)

    def test_later_finds_follow_priority_and_wait_only_for_their_turn(self, gates):
        phone, first_gate, second_gate = submit(), gates(), gates()
        first, second = TreeOnly(phone, PhoneDriver(phone), first_gate), TreeOnly(phone, PhoneDriver(phone), second_gate)
        results = screen([first, second, PhoneCamera(phone, PhoneDriver(phone))], PhoneOCR(phone)).locate("Submit")
        assert kinds([next(results)]) == ["TextDetectionStrategy"]
        first_gate.set()
        delivered = []
        worker = threading.Thread(target=lambda: delivered.append(next(results)))
        worker.start()
        worker.join(WAIT_S / 5)
        try:
            assert ([r.strategy.element_source for r in delivered], second_gate.is_set()) == ([first], False)
        finally:
            second_gate.set()
            worker.join(WAIT_S)
        assert next(results).strategy.element_source is second

    def test_a_vision_lookup_below_the_first_find_reads_a_new_frame(self):
        phone = Phone([Node("Submit", (50, 50))], drawing=1)
        results = screen([AlwaysThere(phone, PhoneDriver(phone))], PhoneOCR(phone)).locate("Submit")
        assert kinds([next(results)]) == ["TextElementStrategy"]
        assert kinds(results) == ["TextDetectionStrategy"]

    def test_a_dead_camera_stops_the_race_before_it_starts(self, gates):
        phone = submit()
        native = GatedSource(phone, PhoneDriver(phone), gates(is_open=True))
        results = screen([native, DeadCapture(phone, PhoneDriver(phone))], PhoneOCR(phone)).locate("Submit")
        with pytest.raises(OpticsError) as caught:
            next(results)
        assert (caught.value.code, native.calls) == (Code.E0106, 0)

    def test_a_dead_session_after_the_first_find_raises_at_once(self, gates):
        phone, slow = submit(), gates()
        results = screen([GatedSource(phone, PhoneDriver(phone), slow)], PhoneOCR(phone)).locate("Submit")
        assert kinds([next(results)]) == ["TextDetectionStrategy"]
        phone.gone = True
        slow.set()
        with pytest.raises(OpticsError) as caught:
            next(results)
        assert caught.value.code == Code.E0106

    def test_a_caller_that_needs_the_element_turns_the_race_off(self, gates):
        phone = submit()
        ocr = GatedOCR(phone, gates())
        results = screen([PhoneSource(phone, PhoneDriver(phone))], ocr).locate("Submit", race=False)
        assert (kinds([next(results)]), ocr.calls) == (["TextElementStrategy"], 0)

    def test_a_miss_reads_as_it_does_in_order(self):
        def miss(mode):
            phone = Phone([])
            results = screen([PhoneSource(phone, PhoneDriver(phone))], PhoneOCR(phone), mode=mode).locate("Submit")
            with pytest.raises(OpticsError) as caught:
                next(results)
            return caught.value.code, str(caught.value)

        assert miss("race") == miss("ordered")


class TestRaceKeywords:
    def test_press_element_taps_once(self, tmp_path):
        phone = submit()
        phone_keywords(phone, tmp_path, ocr=True, locate_mode="race").action_keyword.press_element("Submit")
        assert phone.taps == [(50, 50)]

    def test_a_press_on_a_vision_point_repeats_as_asked(self, tmp_path):
        phone = submit()
        phone_keywords(phone, tmp_path, ocr=True, locate_mode="race").action_keyword.press_element("TEXT_ONLY:Submit", repeat="3")
        assert phone.taps == [(50, 50)] * 3

    def test_get_text_reads_the_native_element(self, tmp_path):
        phone = submit()
        assert phone_keywords(phone, tmp_path, ocr=True, locate_mode="race").action_keyword.get_text("Submit") == "Submit"


class TestLocateModeConfig:
    def test_an_unknown_mode_is_refused_in_config(self):
        with pytest.raises(ValidationError):
            Config(locate_mode="fastest")

    def test_an_unknown_mode_is_refused_by_the_strategy_manager(self):
        phone = submit()
        sources = [PhoneSource(phone, PhoneDriver(phone))]
        with pytest.raises(OpticsError) as caught:
            screen(sources, mode="fastest")
        assert caught.value.code == Code.E0501
