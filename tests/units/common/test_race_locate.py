import threading
import time
from contextvars import ContextVar
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import (
    LocateResult,
    LocatorStrategy,
    StrategyManager,
    TextDetectionStrategy,
    _held_frames,
)


class _FakeSource:
    def __init__(self, driver=None, moves_screen: bool = False):
        self.driver = driver if driver is not None else object()
        self.LOOKUP_MOVES_SCREEN = moves_screen

    def capture(self):
        return None


class _FakeNativeStrategy(LocatorStrategy):
    def __init__(self, source, delay_s: float, result=None, exc: Exception | None = None, tracker: list | None = None):
        self._element_source = source
        self._delay_s = delay_s
        self._result = result
        self._exc = exc
        self._tracker = tracker

    @property
    def element_source(self):
        return self._element_source

    def check_elements(self, elements, rule="any", visible_only=False):
        return False, None

    def supports(self, element_type: str, element_source) -> bool:
        return True

    def locate(self, element: str, index: int = 0):
        if self._tracker is not None:
            self._tracker.append(("start", id(self)))
        time.sleep(self._delay_s)
        if self._tracker is not None:
            self._tracker.append(("end", id(self)))
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeVisionStrategy(TextDetectionStrategy):
    def __init__(self, source, delay_s: float, result=None, exc: Exception | None = None, on_locate=None):
        self._element_source = source
        self.text_detection = MagicMock()
        self._delay_s = delay_s
        self._result = result
        self._exc = exc
        self._on_locate = on_locate
        self.calls = 0

    @property
    def element_source(self):
        return self._element_source

    def supports(self, element_type: str, element_source) -> bool:
        return True

    def locate(self, element: str, index: int = 0):
        self.calls += 1
        if self._on_locate is not None:
            self._on_locate()
        time.sleep(self._delay_s)
        if self._exc is not None:
            raise self._exc
        return (self._result, None) if self._result is not None else None


def _make_manager(strategies: list, locate_mode: str = "race") -> StrategyManager:
    sm = object.__new__(StrategyManager)
    sm.element_source = InstanceFallback([s.element_source for s in strategies])
    sm.annotate_assertions = False
    sm.locate_mode = locate_mode
    sm.locator_strategies = strategies
    return sm


def test_config_locate_mode_default_and_validation():
    assert Config().locate_mode == "ordered"
    assert Config(locate_mode="race").locate_mode == "race"
    with pytest.raises(ValidationError):
        Config(locate_mode="parallel")  # type: ignore[arg-type]


def test_race_mode_yields_fast_vision_before_slow_native_miss():
    shared_driver = object()
    native = _FakeNativeStrategy(_FakeSource(shared_driver), delay_s=0.35, result=None)
    vision = _FakeVisionStrategy(_FakeSource(shared_driver), delay_s=0.04, result=(100, 200))

    sm = _make_manager([native, vision], locate_mode="race")
    t0 = time.monotonic()
    gen = sm.locate("Login")
    first = next(gen)
    elapsed = time.monotonic() - t0
    gen.close()

    assert isinstance(first, LocateResult)
    assert first.value == (100, 200)
    assert elapsed < 0.25


def test_race_mode_serializes_native_strategies_on_same_driver():
    shared_driver = object()
    events: list = []
    n1 = _FakeNativeStrategy(_FakeSource(shared_driver), delay_s=0.02, result=None, tracker=events)
    n2 = _FakeNativeStrategy(_FakeSource(shared_driver), delay_s=0.02, result="native_hit", tracker=events)
    vision = _FakeVisionStrategy(_FakeSource(shared_driver), delay_s=0.01, result=None)

    sm = _make_manager([n1, n2, vision], locate_mode="race")
    gen = sm.locate("Submit")
    first = next(gen)
    gen.close()

    assert first.value == "native_hit"
    # n1 must finish before n2 starts
    assert events.index(("end", id(n1))) < events.index(("start", id(n2)))


def test_race_mode_fallback_yields_remaining_in_priority_order_and_refreshes_vision():
    d1, d2 = object(), object()
    native_slow = _FakeNativeStrategy(_FakeSource(d1), delay_s=0.08, result="native_el")
    vision_fast = _FakeVisionStrategy(_FakeSource(d2), delay_s=0.02, result=(50, 60))
    vision_slow = _FakeVisionStrategy(_FakeSource(object()), delay_s=0.10, result=(70, 80))

    sm = _make_manager([native_slow, vision_fast, vision_slow], locate_mode="race")
    token = _held_frames.set({id(vision_slow.element_source): "stale_frame"})
    try:
        results = list(sm.locate("Next"))
    finally:
        _held_frames.reset(token)

    # First yielded is the fastest (vision_fast), then remaining in priority order (native_slow, vision_slow)
    assert [r.value for r in results] == [(50, 60), "native_el", (70, 80)]
    # vision_slow was re-evaluated with a fresh frame on fallback
    assert vision_slow.calls == 2


def test_race_mode_disabled_when_source_moves_screen():
    moving_source = _FakeSource(moves_screen=True)
    native = _FakeNativeStrategy(moving_source, delay_s=0.05, result="native_first")
    vision = _FakeVisionStrategy(_FakeSource(), delay_s=0.01, result=(1, 2))

    sm = _make_manager([native, vision], locate_mode="race")
    first = next(sm.locate("Button"))
    assert first.value == "native_first"


def test_race_mode_raises_e0106_immediately_on_dead_session():
    dead = OpticsError(Code.E0106, message="session is dead")
    native = _FakeNativeStrategy(_FakeSource(), delay_s=0.02, exc=dead)
    vision = _FakeVisionStrategy(_FakeSource(), delay_s=0.30, result=(10, 10))

    sm = _make_manager([native, vision], locate_mode="race")
    gen = sm.locate("Home")
    with pytest.raises(OpticsError) as exc_info:
        next(gen)
    assert exc_info.value.code == Code.E0106


def test_race_mode_raises_e0201_when_all_miss():
    native = _FakeNativeStrategy(_FakeSource(), delay_s=0.02, result=None)
    vision = _FakeVisionStrategy(_FakeSource(), delay_s=0.02, result=None)

    sm = _make_manager([native, vision], locate_mode="race")
    gen = sm.locate("Missing")
    with pytest.raises(ElementNotFound) as exc_info:
        list(gen)
    assert exc_info.value.code == Code.E0201


def test_race_mode_propagates_contextvars_to_lane_threads():
    ctx_var: ContextVar[str] = ContextVar("test_ctx", default="unset")
    observed: list[str] = []

    native = _FakeNativeStrategy(_FakeSource(), delay_s=0.05, result=None)
    vision = _FakeVisionStrategy(
        _FakeSource(), delay_s=0.01, result=(5, 5), on_locate=lambda: observed.append(ctx_var.get())
    )

    sm = _make_manager([native, vision], locate_mode="race")
    tok = ctx_var.set("caller_value")
    try:
        gen = sm.locate("Target")
        next(gen)
        gen.close()
    finally:
        ctx_var.reset(tok)

    assert observed == ["caller_value"]


def test_session_config_locate_mode_default_and_validation():
    from optics_framework.common.expose_api import SessionConfig

    assert SessionConfig().locate_mode == "ordered"
    assert SessionConfig(locate_mode="race").locate_mode == "race"
    with pytest.raises(ValidationError):
        SessionConfig(locate_mode="invalid")  # type: ignore[arg-type]


def test_race_mode_fallback_retries_vision_that_initially_missed():
    native = _FakeNativeStrategy(_FakeSource(), delay_s=0.05, result="native_first")
    vision = _FakeVisionStrategy(_FakeSource(), delay_s=0.01, result=None)

    def _dynamic_locate(element: str, index: int = 0):
        vision.calls += 1
        return ((42, 84), None) if vision.calls >= 2 else None

    vision.locate = _dynamic_locate  # type: ignore[method-assign]
    sm = _make_manager([native, vision], locate_mode="race")
    results = list(sm.locate("RetryMe"))

    assert [r.value for r in results] == ["native_first", (42, 84)]
    assert vision.calls == 2


def test_race_mode_serializes_same_driver_native_lookups_across_invocations():
    shared_driver = object()
    events: list[tuple[str, int]] = []
    native_done = threading.Event()
    native = _FakeNativeStrategy(_FakeSource(shared_driver), delay_s=0.08, result=None, tracker=events)
    orig_locate = native.locate

    def _tracked_locate(element: str, index: int = 0):
        try:
            return orig_locate(element, index)
        finally:
            native_done.set()

    native.locate = _tracked_locate  # type: ignore[method-assign]
    vision = _FakeVisionStrategy(_FakeSource(shared_driver), delay_s=0.01, result=(9, 9))

    sm = _make_manager([native, vision], locate_mode="race")
    # First keyword returns quickly on vision while native is still in flight.
    g1 = sm.locate("First")
    assert next(g1).value == (9, 9)
    g1.close()

    # Second keyword starts immediately; its native lookup must wait for the first native call to end.
    g2 = sm.locate("Second")
    assert next(g2).value == (9, 9)
    g2.close()

    assert native_done.wait(timeout=2.0)
    starts = [i for i, (ev, _) in enumerate(events) if ev == "start"]
    ends = [i for i, (ev, _) in enumerate(events) if ev == "end"]
    if len(starts) >= 2:
        assert ends[0] < starts[1]
