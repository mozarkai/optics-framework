"""Deterministic tests for opt-in concurrent StrategyManager.locate()."""
from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace
from typing import Any, Optional

import numpy as np
import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common import keyword_outcome
from optics_framework.common import strategies as strategies_mod
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager, one_capture_per_source
from optics_framework.common.text_interface import TextInterface
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.engines.drivers.selenium import SeleniumDriver


class _AuditedDriver:
    """Minimal audited driver exposing explicit locate_resource_tokens."""

    def __init__(self, shared_session: Any = None):
        self._session = shared_session if shared_session is not None else object()
        self.pressed: list[Any] = []
        self.attempts: list[Any] = []
        self.fail_values: set[Any] = set()

    def locate_resource_tokens(self) -> frozenset[tuple[str, int]]:
        return frozenset({("driver", id(self)), ("raw_driver", id(self._session))})

    def press_element(self, element: Any, repeat: int = 1, event_name: Any = None) -> None:
        self.attempts.append(element)
        if element in self.fail_values:
            raise RuntimeError(f"action failed on {element}")
        self.pressed.append(element)

    def press_coordinates(self, x: int, y: int, event_name: Any = None) -> None:
        self.attempts.append((x, y))
        if (x, y) in self.fail_values:
            raise RuntimeError(f"action failed on {(x, y)}")
        self.pressed.append((x, y))


class _UnknownDriver:
    """Custom driver wrapper that does NOT implement locate_resource_tokens (must fail closed)."""

    def __init__(self, hidden_session: Any):
        self._hidden = hidden_session


class _StubSource(ElementSourceInterface):
    """Configurable element source for deterministic concurrency tests."""

    def __init__(
        self,
        driver: Any = None,
        locate_fn=None,
        capture_fn=None,
        thread_safe: bool = False,
    ):
        self.driver = driver
        self._locate_fn = locate_fn
        self._capture_fn = capture_fn
        self.THREAD_SAFE_LOCATE = thread_safe
        self.locate_calls = 0
        self.capture_calls = 0

    def capture(self) -> np.ndarray:
        self.capture_calls += 1
        if self._capture_fn is not None:
            return self._capture_fn()
        return np.full((20, 20, 3), 42, dtype=np.uint8)

    def locate(self, element: Any, index: int | None = None) -> Any:
        self.locate_calls += 1
        if self._locate_fn is not None:
            return self._locate_fn(element, index)
        return None

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError

    def get_interactive_elements(self, filter_config: Optional[list[str]] = None, compact: bool = False) -> list:
        raise NotImplementedError


class _LocateOnlySource(_StubSource):
    """Source without capture() so only XPath/TextElement strategies attach to it."""

    def capture(self) -> np.ndarray:
        raise NotImplementedError("locate only")


class _CaptureOnlySource(_StubSource):
    """Source without locate() so only vision strategies attach to it."""

    def locate(self, element: Any, index: int | None = None) -> Any:
        raise NotImplementedError("capture only")


class _StubOCR(TextInterface):
    def __init__(self, fn):
        self._fn = fn

    def detect_text(self, input_data):
        return self._fn(input_data)


def _ocr_hit(text: str, x: int = 10, y: int = 12):
    box = [(x - 2, y - 2), (x + 2, y - 2), (x + 2, y + 2), (x - 2, y + 2)]
    return text, [(box, text, 0.99)]


class _ConcurrencyTracker:
    """Tracks peak simultaneous entries to prove serialization vs. parallelism."""

    def __init__(self):
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls = 0

    def enter(self) -> None:
        with self._lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)

    def exit(self) -> None:
        with self._lock:
            self.active -= 1


def _manager(sources, text_detection=None, image_detection=None, *, parallel_locate=True, locate_timeout=None):
    return StrategyManager(
        InstanceFallback(sources),
        text_detection=text_detection,
        image_detection=image_detection,
        parallel_locate=parallel_locate,
        locate_timeout=locate_timeout,
    )


class TestConcurrentWinnerSelection:
    def test_first_strategy_succeeds_immediately_while_slower_lane_blocked(self):
        release_slow = threading.Event()
        fast_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "fast-hit", thread_safe=True)
        slow_src = _LocateOnlySource(
            driver=_AuditedDriver(),
            locate_fn=lambda el, idx: (release_slow.wait(timeout=5.0), "slow-hit")[1],
            thread_safe=True,
        )
        manager = _manager([fast_src, slow_src], parallel_locate=True)
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "fast-hit"
        finally:
            gen.close()
            release_slow.set()

    def test_slower_priority_lane_wins_before_blocked_higher_priority_lane(self):
        release_first = threading.Event()
        first_entered = threading.Event()

        def blocked_first(el, idx):
            first_entered.set()
            release_first.wait(timeout=5.0)
            return "first-hit"

        def fast_second(el, idx):
            first_entered.wait(timeout=5.0)
            return "second-hit"

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=blocked_first, thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=fast_second, thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True)
        gen = manager.locate("Submit")
        try:
            winner = next(gen)
            assert winner.value == "second-hit"
        finally:
            gen.close()
            release_first.set()

    def test_simultaneous_successes_break_ties_by_priority(self, monkeypatch):
        after_first_yield = threading.Event()
        both_remaining_published = threading.Event()
        published_hits: list[str] = []
        pub_lock = threading.Lock()
        orig_step = StrategyManager._run_lane_step

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit:
                # orig_step already placed the hit event onto result_queue.
                val = (
                    "first-priority" if strategy.element_source is s1
                    else ("second-priority" if strategy.element_source is s2 else "third-priority")
                )
                with pub_lock:
                    published_hits.append(val)
                    if {"first-priority", "second-priority"}.issubset(published_hits):
                        both_remaining_published.set()
            return hit

        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)

        def first_hit(el, idx):
            after_first_yield.wait(timeout=5.0)
            return "first-priority"

        def second_hit(el, idx):
            after_first_yield.wait(timeout=5.0)
            return "second-priority"

        def third_hit(el, idx):
            return "third-priority"

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=first_hit, thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=second_hit, thread_safe=True)
        s3 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=third_hit, thread_safe=True)
        manager = _manager([s1, s2, s3], parallel_locate=True)
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "third-priority"
            after_first_yield.set()
            assert both_remaining_published.wait(timeout=5.0)
            # With both remaining hits queued, priority tie-break must yield first-priority before second-priority.
            rest = [r.value for r in gen]
            assert rest == ["first-priority", "second-priority"]
        finally:
            after_first_yield.set()
            gen.close()


class TestDriverQuiescenceAndIsolation:
    def test_vision_winner_waits_for_same_driver_native_rpc_before_yielding(self):
        shared_driver = _AuditedDriver()
        native_started = threading.Event()
        release_native = threading.Event()
        native_finished = threading.Event()
        vision_done = threading.Event()
        yielded_before_native_finished = threading.Event()

        def slow_native_miss(el, idx):
            native_started.set()
            release_native.wait(timeout=5.0)
            native_finished.set()
            return None

        def fast_ocr(frame):
            native_started.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 10, 12)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=slow_native_miss)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager([native_src, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)

        received: list[Any] = []

        def consumer():
            with one_capture_per_source():
                gen = manager.locate("Submit")
                try:
                    res = next(gen)
                    if not native_finished.is_set():
                        yielded_before_native_finished.set()
                    received.append(res.value)
                finally:
                    gen.close()

        thread = threading.Thread(target=consumer)
        thread.start()
        assert vision_done.wait(timeout=5.0)
        # Consumer must still be waiting for the same-driver native RPC to finish.
        assert thread.is_alive()
        assert not received
        release_native.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not yielded_before_native_finished.is_set()
        assert received == [(10, 12)]

    def test_quiescence_timeout_refuses_to_yield_on_busy_driver(self):
        shared_driver = _AuditedDriver()
        release_native = threading.Event()
        native_started = threading.Event()

        def stuck_native(el, idx):
            native_started.set()
            release_native.wait(timeout=5.0)
            return None

        def fast_ocr(frame):
            native_started.wait(timeout=5.0)
            return _ocr_hit("Submit", 10, 12)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=stuck_native)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(fast_ocr),
            parallel_locate=True,
            locate_timeout=0.05,
        )
        try:
            with one_capture_per_source(), pytest.raises(OpticsError) as caught:
                next(manager.locate("Submit"))
            assert caught.value.code == Code.E0201
            assert "timed out" in str(caught.value).lower() or isinstance(caught.value.__cause__, TimeoutError)
        finally:
            release_native.set()

    def test_quiescence_upgrades_to_higher_priority_native_hit(self):
        shared_driver = _AuditedDriver()
        native_started = threading.Event()
        vision_done = threading.Event()

        def native_hit(el, idx):
            native_started.set()
            vision_done.wait(timeout=5.0)
            return "native-handle"

        def fast_ocr(frame):
            native_started.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 10, 12)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=native_hit)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager([native_src, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)
        with one_capture_per_source():
            results = list(manager.locate("Submit"))
        assert [r.value for r in results] == ["native-handle", (10, 12)]

    def test_lane_parks_after_hit_so_next_strategy_does_not_run_during_act(self):
        shared_driver = _AuditedDriver()
        second_started = threading.Event()

        def first_hit(el, idx):
            return "first-in-lane"

        def second_in_same_lane(el, idx):
            second_started.set()
            return "second-in-lane"

        other_done = threading.Event()
        other_src = _LocateOnlySource(
            driver=_AuditedDriver(),
            locate_fn=lambda el, idx: (other_done.wait(timeout=5.0), None)[1],
            thread_safe=True,
        )
        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=first_hit)
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=second_in_same_lane)
        manager = _manager([s1, s2, other_src], parallel_locate=True)
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "first-in-lane"
            # While suspended at yield (simulating act()), s2 in the same lane must NOT have started.
            assert not second_started.is_set()
        finally:
            gen.close()
            other_done.set()
        assert not second_started.is_set()

    def test_quiescence_pauses_multi_entry_lane_before_next_entry_without_deadlock(self, monkeypatch):
        shared_driver = _AuditedDriver()
        captured_lanes: list[Any] = []
        lanes_ready = threading.Event()
        real_partition = strategies_mod._partition_lanes

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes[:] = lanes
            lanes_ready.set()
            return lanes

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)

        first_started = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()
        vision_done = threading.Event()

        def first_miss(el, idx):
            first_started.set()
            release_first.wait(timeout=5.0)
            return None

        def second_hit(el, idx):
            second_started.set()
            return "second-native"

        def fast_ocr(frame):
            first_started.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 10, 12)

        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=first_miss)
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=second_hit)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager([s1, s2, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)

        received: list[Any] = []

        def consumer():
            with one_capture_per_source():
                gen = manager.locate("Submit")
                try:
                    res = next(gen)
                    received.append(res.value)
                    assert not second_started.is_set()
                finally:
                    gen.close()

        thread = threading.Thread(target=consumer)
        thread.start()
        try:
            assert vision_done.wait(timeout=5.0)
            assert lanes_ready.wait(timeout=5.0)
            native_lane = next(lane for lane in captured_lanes if len(lane.entries) == 2)
            assert native_lane.pause_event.wait(timeout=5.0)
            release_first.set()
            thread.join(timeout=5.0)
        finally:
            release_first.set()
        assert not thread.is_alive()
        assert received == [(10, 12)]
        assert not second_started.is_set()


class TestThreadSafeLocateActionQuiescence:
    def test_thread_safe_native_lookup_blocks_vision_action_on_same_driver(self):
        shared_driver = _AuditedDriver()
        native_started = threading.Event()
        release_native = threading.Event()
        native_finished = threading.Event()
        vision_done = threading.Event()
        yielded_before_native_finished = threading.Event()

        def blocked_native_miss(el, idx):
            native_started.set()
            release_native.wait(timeout=5.0)
            native_finished.set()
            return None

        def fast_ocr(frame):
            native_started.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 10, 12)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=blocked_native_miss, thread_safe=True)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager([native_src, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)

        received: list[Any] = []

        def consumer():
            with one_capture_per_source():
                gen = manager.locate("Submit")
                try:
                    res = next(gen)
                    if not native_finished.is_set():
                        yielded_before_native_finished.set()
                    received.append(res.value)
                finally:
                    gen.close()

        thread = threading.Thread(target=consumer)
        thread.start()
        try:
            assert vision_done.wait(timeout=5.0)
            assert thread.is_alive()
            assert not received
        finally:
            release_native.set()
            thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not yielded_before_native_finished.is_set()
        assert received == [(10, 12)]

    def test_independent_thread_safe_lookups_run_concurrently(self):
        barrier = threading.Barrier(2, timeout=5.0)
        tracker = _ConcurrencyTracker()

        def concurrent_hit(tag: str):
            def _fn(el, idx):
                tracker.enter()
                try:
                    barrier.wait()
                    return tag
                finally:
                    tracker.exit()
            return _fn

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=concurrent_hit("ts-d1"), thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=concurrent_hit("ts-d2"), thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True)
        results = list(manager.locate("Submit"))
        assert tracker.peak == 2
        assert {r.value for r in results} == {"ts-d1", "ts-d2"}

    def test_shared_driver_thread_safe_lookups_overlap_and_block_action_until_all_finish(self):
        shared_driver = _AuditedDriver()
        barrier = threading.Barrier(2, timeout=5.0)
        tracker = _ConcurrencyTracker()
        both_active = threading.Event()
        release_s1 = threading.Event()
        release_s2 = threading.Event()
        s1_finished = threading.Event()
        s2_finished = threading.Event()
        vision_done = threading.Event()
        yielded_before_both_finished = threading.Event()

        def lookup_s1(el, idx):
            tracker.enter()
            try:
                barrier.wait()
                both_active.set()
                release_s1.wait(timeout=5.0)
                s1_finished.set()
                return None
            finally:
                tracker.exit()

        def lookup_s2(el, idx):
            tracker.enter()
            try:
                barrier.wait()
                both_active.set()
                release_s2.wait(timeout=5.0)
                s2_finished.set()
                return None
            finally:
                tracker.exit()

        def fast_ocr(frame):
            both_active.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 14, 16)

        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=lookup_s1, thread_safe=True)
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lookup_s2, thread_safe=True)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager([s1, s2, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)

        received: list[Any] = []

        def consumer():
            with one_capture_per_source():
                gen = manager.locate("Submit")
                try:
                    res = next(gen)
                    if not (s1_finished.is_set() and s2_finished.is_set()):
                        yielded_before_both_finished.set()
                    received.append(res.value)
                finally:
                    gen.close()

        thread = threading.Thread(target=consumer)
        thread.start()
        try:
            assert both_active.wait(timeout=5.0)
            assert vision_done.wait(timeout=5.0)
            assert thread.is_alive()
            assert not received
            release_s1.set()
            assert s1_finished.wait(timeout=5.0)
            # s2 is still active on shared_driver, so the vision hit must still wait.
            assert thread.is_alive()
            assert not received
        finally:
            release_s1.set()
            release_s2.set()
            thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert tracker.peak == 2
        assert not yielded_before_both_finished.is_set()
        assert received == [(14, 16)]

    def test_thread_safe_source_on_unknown_driver_blocks_action_on_potentially_shared_driver(self):
        unknown_driver = _UnknownDriver(object())
        audited_driver = _AuditedDriver()
        unknown_started = threading.Event()
        release_unknown = threading.Event()
        unknown_finished = threading.Event()
        vision_done = threading.Event()
        yielded_before_unknown_finished = threading.Event()

        def blocked_unknown_miss(el, idx):
            unknown_started.set()
            release_unknown.wait(timeout=5.0)
            unknown_finished.set()
            return None

        def fast_ocr(frame):
            unknown_started.wait(timeout=5.0)
            vision_done.set()
            return _ocr_hit("Submit", 10, 12)

        ts_unknown_src = _LocateOnlySource(driver=unknown_driver, locate_fn=blocked_unknown_miss, thread_safe=True)
        vision_src = _CaptureOnlySource(driver=audited_driver)
        manager = _manager([ts_unknown_src, vision_src], text_detection=_StubOCR(fast_ocr), parallel_locate=True)

        # Verify unknown resource is never treated as empty or isolated for action quiescence.
        ts_strategy = next(s for s in manager.locator_strategies if s.element_source is ts_unknown_src)
        assert strategies_mod._UNKNOWN_SHARED_RESOURCE in strategies_mod._quiescence_resources(ts_strategy, set())
        assert strategies_mod._UNKNOWN_SHARED_RESOURCE in strategies_mod._action_resources(ts_strategy)

        received: list[Any] = []

        def consumer():
            with one_capture_per_source():
                gen = manager.locate("Submit")
                try:
                    res = next(gen)
                    if not unknown_finished.is_set():
                        yielded_before_unknown_finished.set()
                    received.append(res.value)
                finally:
                    gen.close()

        thread = threading.Thread(target=consumer)
        thread.start()
        try:
            assert vision_done.wait(timeout=5.0)
            assert thread.is_alive()
            assert not received
        finally:
            release_unknown.set()
            thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not yielded_before_unknown_finished.is_set()
        assert received == [(10, 12)]


class TestConservativeResourceAffinity:
    def test_two_wrappers_sharing_hidden_session_are_serialized(self):
        shared_backend = object()
        w1 = _AuditedDriver(shared_session=shared_backend)
        w2 = _AuditedDriver(shared_session=shared_backend)
        tracker = _ConcurrencyTracker()

        def tracked_miss(el, idx):
            tracker.enter()
            try:
                return None
            finally:
                tracker.exit()

        s1 = _LocateOnlySource(driver=w1, locate_fn=tracked_miss)
        s2 = _LocateOnlySource(driver=w2, locate_fn=tracked_miss)
        manager = _manager([s1, s2], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1

    def test_unknown_driver_wrappers_fail_closed_and_serialize(self):
        hidden = object()
        d1 = _UnknownDriver(hidden)
        d2 = _UnknownDriver(hidden)
        tracker = _ConcurrencyTracker()

        def tracked_miss(el, idx):
            tracker.enter()
            try:
                return None
            finally:
                tracker.exit()

        s1 = _LocateOnlySource(driver=d1, locate_fn=tracked_miss)
        s2 = _LocateOnlySource(driver=d2, locate_fn=tracked_miss)
        manager = _manager([s1, s2], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1

    def test_unknown_custom_sources_without_driver_serialize(self):
        tracker = _ConcurrencyTracker()

        def tracked_miss(el, idx):
            tracker.enter()
            try:
                return None
            finally:
                tracker.exit()

        s1 = _LocateOnlySource(driver=None, locate_fn=tracked_miss)
        s2 = _LocateOnlySource(driver=None, locate_fn=tracked_miss)
        manager = _manager([s1, s2], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1

    def test_shared_vision_engine_serializes_across_sources(self):
        tracker = _ConcurrencyTracker()

        def ocr_miss(frame):
            tracker.enter()
            try:
                return "", []
            finally:
                tracker.exit()

        shared_ocr = _StubOCR(ocr_miss)
        s1 = _CaptureOnlySource(driver=_AuditedDriver())
        s2 = _CaptureOnlySource(driver=_AuditedDriver())
        manager = _manager([s1, s2], text_detection=shared_ocr, parallel_locate=True)
        with one_capture_per_source(), pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.peak == 1

    def test_unknown_driver_alongside_audited_driver_fails_closed_and_serializes(self):
        unknown = _UnknownDriver(object())
        audited = _AuditedDriver()
        tracker = _ConcurrencyTracker()
        order: list[str] = []

        def step(tag: str):
            def _fn(el, idx):
                tracker.enter()
                order.append(f"{tag}-start")
                try:
                    return None
                finally:
                    order.append(f"{tag}-end")
                    tracker.exit()
            return _fn

        s_unknown = _LocateOnlySource(driver=unknown, locate_fn=step("unknown"))
        s_audited = _LocateOnlySource(driver=audited, locate_fn=step("audited"))
        manager = _manager([s_unknown, s_audited], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1
        assert order == ["unknown-start", "unknown-end", "audited-start", "audited-end"]

    def test_unknown_source_without_driver_alongside_audited_driver_serializes(self):
        audited = _AuditedDriver()
        tracker = _ConcurrencyTracker()
        order: list[str] = []

        def step(tag: str):
            def _fn(el, idx):
                tracker.enter()
                order.append(f"{tag}-start")
                try:
                    return None
                finally:
                    order.append(f"{tag}-end")
                    tracker.exit()
            return _fn

        s_no_driver = _LocateOnlySource(driver=None, locate_fn=step("nodriver"))
        s_audited = _LocateOnlySource(driver=audited, locate_fn=step("audited"))
        manager = _manager([s_no_driver, s_audited], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1
        assert order == ["nodriver-start", "nodriver-end", "audited-start", "audited-end"]

    def test_independent_audited_drivers_run_concurrently(self):
        barrier = threading.Barrier(2, timeout=5.0)
        tracker = _ConcurrencyTracker()

        def concurrent_hit(tag: str):
            def _fn(el, idx):
                tracker.enter()
                try:
                    barrier.wait()
                    return tag
                finally:
                    tracker.exit()
            return _fn

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=concurrent_hit("d1"))
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=concurrent_hit("d2"))
        manager = _manager([s1, s2], parallel_locate=True)
        results = list(manager.locate("Submit"))
        assert tracker.peak == 2
        assert {r.value for r in results} == {"d1", "d2"}

    def test_audited_builtin_drivers_expose_non_empty_resource_tokens(self):
        appium = object.__new__(Appium)
        appium.driver = object()
        appium.ui_helper = object()
        appium._tv_app = None
        assert ("raw_driver", id(appium.driver)) in appium.locate_resource_tokens()
        assert ("ui_helper", id(appium.ui_helper)) in appium.locate_resource_tokens()

        pw = object.__new__(Playwright)
        pw.page = object()
        pw._context = object()
        pw._browser = None
        pw._electron = None
        assert ("page", id(pw.page)) in pw.locate_resource_tokens()
        assert ("context", id(pw._context)) in pw.locate_resource_tokens()

        sel = object.__new__(SeleniumDriver)
        sel.driver = object()
        assert ("raw_driver", id(sel.driver)) in sel.locate_resource_tokens()


class TestPrecaptureAndDeadline:
    def test_blocking_lower_priority_vision_capture_does_not_starve_higher_priority_native_hit(self):
        capture_entered = threading.Event()
        release_capture = threading.Event()

        def blocking_capture():
            capture_entered.set()
            release_capture.wait(timeout=5.0)
            return np.full((16, 16, 3), 42, dtype=np.uint8)

        native_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "native-hit", thread_safe=True)
        vision_src = _CaptureOnlySource(driver=_AuditedDriver(), capture_fn=blocking_capture)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 5, 5)),
            parallel_locate=True,
            locate_timeout=0.05,
        )
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "native-hit"
            assert native_src.locate_calls == 1
        finally:
            gen.close()
            release_capture.set()

    def test_same_driver_precapture_consuming_deadline_times_out_before_submitting_workers(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        def slow_capture():
            now[0] += 0.6
            return np.full((16, 16, 3), 42, dtype=np.uint8)

        ocr_calls = 0

        def ocr_fn(frame):
            nonlocal ocr_calls
            ocr_calls += 1
            return _ocr_hit("Submit", 5, 5)

        shared_driver = _AuditedDriver()
        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "native")
        vision_src = _CaptureOnlySource(driver=shared_driver, capture_fn=slow_capture)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(ocr_fn),
            parallel_locate=True,
            locate_timeout=0.5,
        )

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert native_src.locate_calls == 0
        assert ocr_calls == 0

    def test_precapture_non_fatal_exception_allows_other_lane_to_succeed(self):
        def broken_capture():
            raise RuntimeError("transient frame read failure")

        native_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "native-hit", thread_safe=True)
        vision_src = _CaptureOnlySource(driver=_AuditedDriver(), capture_fn=broken_capture)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 5, 5)),
            parallel_locate=True,
        )
        first = next(manager.locate("Submit"))
        assert first.value == "native-hit"

    def test_same_driver_precapture_fatal_e0106_aborts_immediately_before_workers(self):
        def dead_capture():
            raise InvalidSessionIdException("session died during capture")

        shared_driver = _AuditedDriver()
        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "native-hit")
        vision_src = _CaptureOnlySource(driver=shared_driver, capture_fn=dead_capture)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 5, 5)),
            parallel_locate=True,
        )
        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0106
        assert native_src.locate_calls == 0

    def test_timeout_expiring_before_worker_submission_skips_remaining_captures_and_workers(self, monkeypatch):
        now = [200.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        def first_capture():
            now[0] += 0.3
            return np.full((16, 16, 3), 10, dtype=np.uint8)

        shared_driver = _AuditedDriver()
        native = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "native")
        v1 = _CaptureOnlySource(driver=shared_driver, capture_fn=first_capture)
        v2 = _CaptureOnlySource(driver=_AuditedDriver())
        manager = _manager(
            [native, v1, v2],
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 5, 5)),
            parallel_locate=True,
            locate_timeout=0.25,
        )

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert v1.capture_calls == 1
        assert v2.capture_calls == 0
        assert native.locate_calls == 0

    def test_timeout_expiring_during_partitioning_aborts_before_worker_submission(self, monkeypatch):
        now = [300.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        real_partition = strategies_mod._partition_lanes

        def slow_partition(ranked, pre_captured_ids):
            now[0] += 0.5
            return real_partition(ranked, pre_captured_ids)

        monkeypatch.setattr(strategies_mod, "_partition_lanes", slow_partition)

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "hit-1", thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "hit-2", thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True, locate_timeout=0.2)

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert s1.locate_calls == 0
        assert s2.locate_calls == 0

    def test_locate_timeout_enforced_when_falling_back_to_sequential_single_lane(self, monkeypatch):
        now = [400.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        def slow_miss(el, idx):
            now[0] += 0.4
            return None

        shared_driver = _AuditedDriver()
        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=slow_miss)
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "late-hit")
        manager = _manager([s1, s2], parallel_locate=True, locate_timeout=0.25)

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert s1.locate_calls == 1
        assert s2.locate_calls == 0

    def test_locate_timeout_enforced_when_falling_back_to_sequential_single_strategy(self, monkeypatch):
        now = [500.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        def slow_miss(el, idx):
            now[0] += 0.4
            return None

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=slow_miss)
        manager = _manager([s1], parallel_locate=True, locate_timeout=0.25)

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert s1.locate_calls == 1

    def test_locate_timeout_enforced_in_default_sequential_mode(self, monkeypatch):
        now = [600.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        def slow_miss(el, idx):
            now[0] += 0.4
            return None

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=slow_miss)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "late-hit")
        manager = _manager([s1, s2], parallel_locate=False, locate_timeout=0.25)

        with pytest.raises(OpticsError) as caught:
            next(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert s1.locate_calls == 1
        assert s2.locate_calls == 0


class TestParkedWorkerCancellation:
    def test_closing_generator_wakes_and_exits_parked_worker(self, monkeypatch):
        captured_lanes: list[Any] = []
        real_partition = strategies_mod._partition_lanes

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes.extend(lanes)
            return lanes

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)

        shared_driver = _AuditedDriver()
        release_other = threading.Event()
        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "first-in-lane")
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "second-in-lane")
        other = _LocateOnlySource(
            driver=_AuditedDriver(),
            locate_fn=lambda el, idx: (release_other.wait(timeout=5.0), None)[1],
            thread_safe=True,
        )
        manager = _manager([s1, s2, other], parallel_locate=True)
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "first-in-lane"
            parked_lane = next(lane for lane in captured_lanes if len(lane.entries) == 2)
            assert parked_lane.idle_event.wait(timeout=5.0)
            assert not parked_lane.done_event.is_set()
        finally:
            gen.close()
            release_other.set()

        # Worker must wake from park_if_paused and run lane.finish() without waiting on interpreter shutdown.
        assert parked_lane.done_event.wait(timeout=5.0)
        assert s2.locate_calls == 0

    def test_e0106_wakes_and_exits_parked_worker(self, monkeypatch):
        captured_lanes: list[Any] = []
        real_partition = strategies_mod._partition_lanes

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes.extend(lanes)
            return lanes

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)

        shared_driver = _AuditedDriver()
        allow_dead = threading.Event()
        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "first-in-lane")
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "second-in-lane")

        def dead_after_yield(el, idx):
            allow_dead.wait(timeout=5.0)
            raise InvalidSessionIdException("session died")

        other = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=dead_after_yield, thread_safe=True)
        manager = _manager([s1, s2, other], parallel_locate=True)
        gen = manager.locate("Submit")
        first = next(gen)
        assert first.value == "first-in-lane"
        parked_lane = next(lane for lane in captured_lanes if len(lane.entries) == 2)
        other_lane = next(lane for lane in captured_lanes if len(lane.entries) == 1)
        assert parked_lane.idle_event.wait(timeout=5.0)
        assert not parked_lane.done_event.is_set()

        allow_dead.set()
        assert other_lane.done_event.wait(timeout=5.0)
        with pytest.raises(OpticsError) as caught:
            next(gen)
        assert caught.value.code == Code.E0106
        assert parked_lane.done_event.wait(timeout=5.0)

    def test_timeout_wakes_and_exits_parked_worker(self, monkeypatch):
        captured_lanes: list[Any] = []
        lanes_ready = threading.Event()
        real_partition = strategies_mod._partition_lanes

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes[:] = lanes
            lanes_ready.set()
            return lanes

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)

        d1 = _AuditedDriver()
        d2 = _AuditedDriver()
        s1_entered = threading.Event()
        release_s1 = threading.Event()
        release_stuck = threading.Event()

        def s1_miss(el, idx):
            s1_entered.set()
            release_s1.wait(timeout=5.0)
            return None

        def fast_ocr(frame):
            s1_entered.wait(timeout=5.0)
            return _ocr_hit("Submit", 10, 12)

        s1 = _LocateOnlySource(driver=d1, locate_fn=s1_miss)
        s2 = _LocateOnlySource(driver=d1, locate_fn=lambda el, idx: "never-run")
        stuck = _LocateOnlySource(
            driver=d2,
            locate_fn=lambda el, idx: (release_stuck.wait(timeout=5.0), None)[1],
        )
        # Vision on an unknown driver conflicts with both d1 and d2 at quiescence time:
        # d1 parks between s1 and s2 while d2 blocks until locate_timeout expires.
        vision_src = _CaptureOnlySource(driver=_UnknownDriver(object()))
        manager = _manager(
            [s1, s2, stuck, vision_src],
            text_detection=_StubOCR(fast_ocr),
            parallel_locate=True,
            locate_timeout=0.35,
        )

        observed_parked_before_timeout = threading.Event()

        def observe_park_before_timeout():
            if lanes_ready.wait(timeout=5.0):
                parked = next(lane for lane in captured_lanes if len(lane.entries) == 2)
                if parked.pause_event.wait(timeout=5.0):
                    release_s1.set()
                    if parked.idle_event.wait(timeout=5.0) and not parked.done_event.is_set():
                        observed_parked_before_timeout.set()

        helper = threading.Thread(target=observe_park_before_timeout)
        helper.start()
        try:
            with one_capture_per_source(), pytest.raises(OpticsError) as caught:
                next(manager.locate("Submit"))
            assert caught.value.code == Code.E0201
            assert isinstance(caught.value.__cause__, TimeoutError)
            assert observed_parked_before_timeout.is_set()
            parked_lane = next(lane for lane in captured_lanes if len(lane.entries) == 2)
            assert parked_lane.done_event.wait(timeout=5.0)
            assert s2.locate_calls == 0
        finally:
            release_s1.set()
            release_stuck.set()
            helper.join(timeout=5.0)

    def test_fast_action_fallback_resumes_multi_entry_lane_without_lost_wakeup(self):
        shared_driver = _AuditedDriver()
        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "first-in-lane")
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "second-in-lane")
        other = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
        manager = _manager([s1, s2, other], parallel_locate=True)
        results = list(manager.locate("Submit"))
        assert [r.value for r in results] == ["first-in-lane", "second-in-lane"]


class TestScreenshotImmutability:
    def test_precaptures_once_and_isolates_frame_copies_from_mutation(self):
        original = np.full((16, 16, 3), 77, dtype=np.uint8)
        saw_original = threading.Event()
        mutated_copy = threading.Event()

        def mutating_ocr(frame):
            if int(frame[0, 0, 0]) == 77:
                saw_original.set()
            frame[:] = 0
            mutated_copy.set()
            return _ocr_hit("Submit", 8, 8)

        src = _CaptureOnlySource(driver=_AuditedDriver(), capture_fn=lambda: original)
        native_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
        manager = _manager([native_src, src], text_detection=_StubOCR(mutating_ocr), parallel_locate=True)
        with one_capture_per_source():
            results = list(manager.locate("Submit"))
        assert src.capture_calls == 1
        assert saw_original.is_set()
        assert mutated_copy.is_set()
        assert int(original[0, 0, 0]) == 77
        assert results[0].value == (8, 8)


class TestErrorsCancellationAndActionOnce:
    def test_all_fail_preserves_error_and_ocr_hint(self):
        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
        s2 = _CaptureOnlySource(driver=_AuditedDriver())
        manager = _manager([s1, s2], text_detection=None, parallel_locate=True)
        with pytest.raises(OpticsError) as caught:
            list(manager.locate("Submit"))
        assert caught.value.code == Code.E0201
        assert "OCR is off" in (caught.value.hint or "")

    def test_one_lane_exception_does_not_block_other_lane_success(self):
        def boom(el, idx):
            raise RuntimeError("transient lookup failure")

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=boom, thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "recovered", thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True)
        assert [r.value for r in manager.locate("Submit")] == ["recovered"]

    def test_dead_session_e0106_aborts_immediately(self):
        release_slow = threading.Event()

        def dead(el, idx):
            raise InvalidSessionIdException("session terminated")

        def slow(el, idx):
            release_slow.wait(timeout=5.0)
            return "late"

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=dead, thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=slow, thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True)
        try:
            with pytest.raises(OpticsError) as caught:
                list(manager.locate("Submit"))
            assert caught.value.code == Code.E0106
        finally:
            release_slow.set()

    def test_late_worker_exception_after_close_does_not_mutate_outcome(self):
        s2_entered = threading.Event()
        allow_crash = threading.Event()
        crashed = threading.Event()

        def winner_after_s2_starts(el, idx):
            s2_entered.wait(timeout=5.0)
            return "winner"

        def late_crash(el, idx):
            s2_entered.set()
            allow_crash.wait(timeout=5.0)
            crashed.set()
            raise RuntimeError("late worker error")

        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=winner_after_s2_starts, thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=late_crash, thread_safe=True)
        manager = _manager([s1, s2], parallel_locate=True)

        with keyword_outcome.capture() as outcome:
            gen = manager.locate("Submit")
            first = next(gen)
            assert first.value == "winner"
            keyword_outcome.acted(first.strategy)
            gen.close()
            allow_crash.set()
            assert crashed.wait(timeout=5.0)
            assert outcome.acted is True
            assert outcome.silent is None

    def test_action_keyword_executes_once_and_falls_back_on_act_failure(self):
        d1 = _AuditedDriver()
        d2 = _AuditedDriver()
        d1_located = threading.Event()
        s1 = _LocateOnlySource(
            driver=d1,
            locate_fn=lambda el, idx: (d1_located.set(), "el-1")[1],
            thread_safe=True,
        )
        s2 = _LocateOnlySource(
            driver=d2,
            locate_fn=lambda el, idx: (d1_located.wait(timeout=5.0), "el-2")[1],
            thread_safe=True,
        )

        config = SimpleNamespace(capture_dir=None, popup_rules=[], ai_self_heal=False, save_captures=False)
        builder = SimpleNamespace(
            get_driver=lambda: InstanceFallback([d1, d2]),
            get_element_source=lambda: InstanceFallback([s1, s2]),
            get_image_detection=lambda: None,
            get_text_detection=lambda: None,
            session_config=config,
            event_sdk=None,
            session=None,
        )
        ak = ActionKeyword(builder)
        ak.strategy_manager = _manager([s1, s2], parallel_locate=True)

        ak.press_element("Submit")
        assert len(d1.pressed) + len(d2.pressed) == 1

        # Make the first result arrive first and fail during act(); verify d1 is attempted before d2 succeeds once.
        d1_located.clear()
        d1.attempts.clear()
        d2.attempts.clear()
        d1.pressed.clear()
        d2.pressed.clear()
        d1.fail_values.add("el-1")
        ak.press_element("Submit")
        assert d1.attempts == ["el-1"]
        assert d1.pressed == []
        assert d2.attempts == ["el-2"]
        assert d2.pressed == ["el-2"]

    def test_sequential_default_and_parallel_session_isolation(self):
        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "seq-1", thread_safe=True)
        s2 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "seq-2", thread_safe=True)
        seq_manager = StrategyManager(InstanceFallback([s1, s2]), None, None)
        assert seq_manager.parallel_locate is False
        assert next(seq_manager.locate("Submit")).value == "seq-1"
        assert s2.locate_calls == 0

        def run_session(tag: str) -> str:
            a = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
            b = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: f"hit-{tag}", thread_safe=True)
            mgr = _manager([a, b], parallel_locate=True)
            return next(mgr.locate("Submit")).value

        with ThreadPoolExecutor(max_workers=4) as pool:
            tags = [f"s{i}" for i in range(8)]
            results = list(pool.map(run_session, tags))
        assert results == [f"hit-{tag}" for tag in tags]


class TestCodeRabbitRegressions:
    def test_precaptured_ocr_source_never_falls_back_to_uncoordinated_capture_in_shared_lane(self):
        driver_a = _AuditedDriver()
        driver_b = _AuditedDriver()
        native_a_active = threading.Event()
        release_native_a = threading.Event()
        overlap_detected = threading.Event()

        def slow_native_a(el, idx):
            native_a_active.set()
            release_native_a.wait(timeout=5.0)
            return None

        def capture_a():
            if native_a_active.is_set():
                overlap_detected.set()
            return np.full((16, 16, 3), 55, dtype=np.uint8)

        def failing_capture_b():
            raise RuntimeError("B precapture failed")

        shared_ocr = _StubOCR(lambda frame: ("", []))
        src_a = _StubSource(driver=driver_a, locate_fn=slow_native_a, capture_fn=capture_a)
        src_b = _StubSource(driver=driver_b, locate_fn=lambda el, idx: None, capture_fn=failing_capture_b)
        manager = _manager([src_a, src_b], text_detection=shared_ocr, parallel_locate=True)

        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert src_a.capture_calls == 1
        assert not overlap_detected.is_set()

    def test_queued_ninth_conflicting_lane_does_not_deadlock_quiescence(self, monkeypatch):
        captured_lanes: list[Any] = []
        real_partition = strategies_mod._partition_lanes

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes[:] = lanes
            return lanes

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)

        drivers = [_AuditedDriver() for _ in range(8)]
        release_natives = threading.Event()
        ninth_started = threading.Event()
        # 1 two-entry precaptured vision lane + 7 held native lanes occupy all 8 workers,
        # keeping ninth_ts queued while vision_0 yields first on drivers[0].
        vision_0 = _CaptureOnlySource(driver=drivers[0])
        vision_0b = _CaptureOnlySource(driver=drivers[0])
        sources: list[ElementSourceInterface] = [vision_0, vision_0b]
        for i in range(1, 8):
            sources.append(
                _LocateOnlySource(
                    driver=drivers[i],
                    locate_fn=lambda el, idx, tag=i: (release_natives.wait(timeout=5.0), f"hit-{tag}")[1],
                )
            )
            sources.append(_LocateOnlySource(driver=drivers[i], locate_fn=lambda el, idx, tag=i: f"hit2-{tag}"))
        sources.append(
            _LocateOnlySource(
                driver=drivers[0],
                locate_fn=lambda el, idx: (ninth_started.set(), "late-ninth")[1],
                thread_safe=True,
            )
        )

        manager = _manager(
            sources,
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 10, 12)),
            parallel_locate=True,
            locate_timeout=2.0,
        )
        with one_capture_per_source():
            strategies_mod.screen_of(vision_0)
            strategies_mod.screen_of(vision_0b)
            gen = manager.locate("Submit")
            try:
                first = next(gen)
                assert len(captured_lanes) > strategies_mod._MAX_LOCATE_WORKERS
                assert first.value == (10, 12)
                assert not ninth_started.is_set()
            finally:
                gen.close()
                release_natives.set()

    def test_thread_safe_and_ordinary_lookup_on_same_driver_serialize(self):
        shared_driver = _AuditedDriver()
        tracker = _ConcurrencyTracker()

        def tracked(el, idx):
            tracker.enter()
            try:
                return None
            finally:
                tracker.exit()

        ts_src = _LocateOnlySource(driver=shared_driver, locate_fn=tracked, thread_safe=True)
        ord_src = _LocateOnlySource(driver=shared_driver, locate_fn=tracked, thread_safe=False)
        manager = _manager([ts_src, ord_src], parallel_locate=True)
        with pytest.raises(OpticsError):
            list(manager.locate("Missing"))
        assert tracker.calls == 2
        assert tracker.peak == 1

    def test_precaptured_vision_runs_concurrently_with_same_driver_native_lookup(self):
        shared_driver = _AuditedDriver()
        native_entered = threading.Event()
        ocr_entered = threading.Event()
        barrier = threading.Barrier(2, timeout=5.0)

        def slow_native(el, idx):
            native_entered.set()
            barrier.wait()
            return "native-hit"

        def concurrent_ocr(frame):
            ocr_entered.set()
            barrier.wait()
            return _ocr_hit("Submit", 10, 12)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=slow_native)
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(concurrent_ocr),
            parallel_locate=True,
        )
        results = list(manager.locate("Submit"))
        assert native_entered.is_set() and ocr_entered.is_set()
        assert [r.value for r in results] == ["native-hit", (10, 12)]

    def test_recomputes_queued_ocr_fallback_hit_after_failed_action_changes_screen(self):
        d_native = _AuditedDriver()
        d_vision = _AuditedDriver()
        screen_state = {"version": 1}

        def native_hit(el, idx):
            return "stale-native-btn"

        def capture_vision():
            return np.full((16, 16, 3), screen_state["version"], dtype=np.uint8)

        def ocr_by_frame(frame):
            if int(frame[0, 0, 0]) == 1:
                return _ocr_hit("Submit", 10, 10)
            return _ocr_hit("Submit", 80, 90)

        native_src = _LocateOnlySource(driver=d_native, locate_fn=native_hit, thread_safe=True)
        vision_src = _CaptureOnlySource(driver=d_vision, capture_fn=capture_vision)
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(ocr_by_frame),
            parallel_locate=True,
        )
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == "stale-native-btn"
            # Simulate failed action that changed the screen before resuming fallback.
            screen_state["version"] = 2
            second = next(gen)
            assert second.value == (80, 90)
        finally:
            gen.close()

    def test_appium_precaptured_vision_retains_driver_quiescence_resources(self):
        appium = object.__new__(Appium)
        appium.driver = object()
        appium.ui_helper = object()
        appium._tv = None

        class _AppiumVisionStub(_CaptureOnlySource):
            REQUIRED_DRIVER_TYPE = "appium"

        src = _AppiumVisionStub(driver=appium)
        mgr = _manager([src], text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 10, 12)), parallel_locate=True)
        strat = next(s for s in mgr.locator_strategies if s.element_source is src)
        q_res = strategies_mod._quiescence_resources(strat, {id(src)})
        assert ("driver", id(appium)) in q_res
        assert ("raw_driver", id(appium.driver)) in q_res

    def test_appium_locate_resource_tokens_omits_unbound_tv_method_and_uses_cached_helper(self):
        a1 = object.__new__(Appium)
        a1.driver = object()
        a1.ui_helper = None
        a1._tv = None

        a2 = object.__new__(Appium)
        a2.driver = object()
        a2.ui_helper = None
        tv_helper = object()
        a2._tv = ("sid", tv_helper)

        t1 = a1.locate_resource_tokens()
        t2 = a2.locate_resource_tokens()
        assert not (t1 & t2)
        assert ("tv_app", id(tv_helper)) in t2

    @pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf"), 0, -1, True])
    def test_rejects_non_finite_or_non_positive_locate_timeout(self, bad_timeout):
        s1 = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "ok")
        with pytest.raises(ValueError, match="finite positive"):
            StrategyManager(InstanceFallback([s1]), None, None, locate_timeout=bad_timeout)

    def test_worker_checks_deadline_before_starting_next_strategy_when_yielded(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])

        d1 = _AuditedDriver()
        d2 = _AuditedDriver()
        s2_entered = threading.Event()

        def first_miss(el, idx):
            # Advance clock past deadline while s1 is finishing.
            now[0] = 101.0
            return None

        s1 = _LocateOnlySource(driver=d1, locate_fn=first_miss)
        s2 = _LocateOnlySource(driver=d1, locate_fn=lambda el, idx: (s2_entered.set(), "late")[1])
        fast_winner = _LocateOnlySource(driver=d2, locate_fn=lambda el, idx: "winner", thread_safe=True)
        manager = _manager([fast_winner, s1, s2], parallel_locate=True, locate_timeout=0.5)

        gen = manager.locate("Submit")
        try:
            assert next(gen).value == "winner"
            assert list(gen) == []
            assert not s2_entered.is_set()
            assert s2.locate_calls == 0
        finally:
            gen.close()

    def test_abandoned_timed_out_worker_reserves_driver_against_overlapping_capture(self, monkeypatch):
        shared_driver = _AuditedDriver()
        abandoned_entered = threading.Event()
        release_abandoned = threading.Event()
        overlap_detected = threading.Event()
        abandoned_active = threading.Event()

        def slow_abandoned(el, idx):
            abandoned_active.set()
            abandoned_entered.set()
            release_abandoned.wait(timeout=5.0)
            abandoned_active.clear()
            return None

        def retry_capture():
            if abandoned_active.is_set():
                overlap_detected.set()
            return np.full((16, 16, 3), 30, dtype=np.uint8)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=slow_abandoned, thread_safe=True)
        other_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
        retry_src = _CaptureOnlySource(driver=shared_driver, capture_fn=retry_capture)
        manager = _manager([native_src, other_src, retry_src], parallel_locate=True, locate_timeout=0.05)

        try:
            with pytest.raises(OpticsError) as caught:
                next(manager.locate("Submit"))
            assert caught.value.code == Code.E0201
            assert abandoned_entered.is_set()

            monkeypatch.setattr(strategies_mod, "_ABANDONED_WAIT_S", 0.03)
            with pytest.raises(OpticsError) as busy_err:
                manager.capture_screenshot()
            assert busy_err.value.code == Code.E0303
            assert not overlap_detected.is_set()
        finally:
            release_abandoned.set()

        frame = manager.capture_screenshot()
        assert frame.shape == (16, 16, 3)
        assert not overlap_detected.is_set()

    def test_idle_conflicting_lane_paused_before_yield_cannot_run_during_action(self, monkeypatch):
        shared_driver = _AuditedDriver()
        step1_done = threading.Event()
        step2_gate_reached = threading.Event()
        allow_step2_begin = threading.Event()
        step2_started = threading.Event()
        native_lane_holder: list[Any] = []
        orig_begin = strategies_mod._LocateLane.begin_step

        def gated_begin(self, cancel_event, result_queue, deadline):
            if len(self.entries) == 2 and step1_done.is_set():
                native_lane_holder.append(self)
                step2_gate_reached.set()
                allow_step2_begin.wait(timeout=5.0)
            return orig_begin(self, cancel_event, result_queue, deadline)

        monkeypatch.setattr(strategies_mod._LocateLane, "begin_step", gated_begin)

        s1 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: (step1_done.set(), None)[1])
        s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: (step2_started.set(), "step2-hit")[1])
        vision_src = _CaptureOnlySource(driver=shared_driver)
        manager = _manager(
            [s1, s2, vision_src],
            text_detection=_StubOCR(lambda frame: (step1_done.wait(timeout=5.0), _ocr_hit("Submit", 10, 12))[1]),
            parallel_locate=True,
        )
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert first.value == (10, 12)
            assert step2_gate_reached.wait(timeout=5.0)
            assert native_lane_holder[0].pause_event.is_set()
            allow_step2_begin.set()
            assert not step2_started.is_set()
            second = next(gen)
            assert second.value == "step2-hit"
        finally:
            allow_step2_begin.set()
            gen.close()

    def test_revalidation_resumes_paused_native_lane_after_yield_and_on_drop(self, monkeypatch):
        shared_driver = _AuditedDriver()
        captured_lanes: list[Any] = []
        lanes_ready = threading.Event()
        native_s1_started = threading.Event()
        release_native_s1 = threading.Event()
        vision_published = threading.Event()
        screen_state = {"present": True}
        real_partition = strategies_mod._partition_lanes
        orig_step = StrategyManager._run_lane_step

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes[:] = lanes
            lanes_ready.set()
            return lanes

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit and strategy.element_source is vision_src:
                vision_published.set()
            return hit

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)
        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)

        def native_s1_miss(el, idx):
            native_s1_started.set()
            release_native_s1.wait(timeout=5.0)
            return None

        def ocr_fn(frame):
            if int(frame[0, 0, 0]) == 1:
                return _ocr_hit("Submit", 10, 12)
            return "", []

        first_winner = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "first-hit", thread_safe=True)
        native_s1 = _LocateOnlySource(driver=shared_driver, locate_fn=native_s1_miss)
        native_s2 = _LocateOnlySource(driver=shared_driver, locate_fn=lambda el, idx: "native-s2-fallback")
        vision_src = _CaptureOnlySource(
            driver=shared_driver,
            capture_fn=lambda: np.full((16, 16, 3), 1 if screen_state["present"] else 2, dtype=np.uint8),
        )
        manager = _manager(
            [first_winner, native_s1, native_s2, vision_src],
            text_detection=_StubOCR(ocr_fn),
            parallel_locate=True,
            locate_timeout=3.0,
        )
        gen = manager.locate("Submit")
        second_result: list[Any] = []

        def resume_consumer():
            second_result.append(next(gen).value)

        try:
            assert next(gen).value == "first-hit"
            assert lanes_ready.wait(timeout=5.0)
            assert native_s1_started.wait(timeout=5.0)
            assert vision_published.wait(timeout=5.0)
            screen_state["present"] = False
            native_lane = next(lane for lane in captured_lanes if len(lane.entries) == 2)
            consumer = threading.Thread(target=resume_consumer)
            consumer.start()
            assert native_lane.pause_event.wait(timeout=5.0)
            release_native_s1.set()
            consumer.join(timeout=5.0)
            assert not consumer.is_alive()
            assert second_result == ["native-s2-fallback"]
        finally:
            release_native_s1.set()
            gen.close()

    def test_dropped_stale_vision_hit_does_not_cancel_remaining_active_lanes(self, monkeypatch):
        screen_state = {"present": True}
        slow_entered = threading.Event()
        release_slow = threading.Event()
        vision_published = threading.Event()
        orig_step = StrategyManager._run_lane_step
        orig_wait = StrategyManager._wait_for_next_event

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit and strategy.element_source is vision_src:
                vision_published.set()
            return hit

        def spy_wait(self, state, *args, **kwargs):
            if not screen_state["present"] and not state.ready_hits:
                release_slow.set()
            return orig_wait(self, state, *args, **kwargs)

        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)
        monkeypatch.setattr(StrategyManager, "_wait_for_next_event", spy_wait)

        def ocr_fn(frame):
            if int(frame[0, 0, 0]) == 1:
                return _ocr_hit("Submit", 10, 12)
            return "", []

        def slow_native_hit(el, idx):
            slow_entered.set()
            release_slow.wait(timeout=5.0)
            return "slow-native-hit"

        fast_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "fast-hit", thread_safe=True)
        vision_src = _CaptureOnlySource(
            driver=_AuditedDriver(),
            capture_fn=lambda: np.full((16, 16, 3), 1 if screen_state["present"] else 2, dtype=np.uint8),
        )
        slow_src = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=slow_native_hit, thread_safe=True)
        manager = _manager(
            [fast_src, vision_src, slow_src],
            text_detection=_StubOCR(ocr_fn),
            parallel_locate=True,
            locate_timeout=3.0,
        )
        gen = manager.locate("Submit")
        try:
            assert next(gen).value == "fast-hit"
            assert vision_published.wait(timeout=5.0)
            assert slow_entered.wait(timeout=5.0)
            screen_state["present"] = False
            assert next(gen).value == "slow-native-hit"
        finally:
            release_slow.set()
            gen.close()

    def test_revalidation_does_not_drop_lower_rank_hit_or_duplicate_vision_hit(self, monkeypatch):
        shared_driver = _AuditedDriver()
        captured_lanes: list[Any] = []
        lanes_ready = threading.Event()
        native_started = threading.Event()
        release_native = threading.Event()
        vision_published = threading.Event()
        screen_version = {"v": 1}
        real_partition = strategies_mod._partition_lanes
        orig_step = StrategyManager._run_lane_step

        def spy_partition(ranked, pre_captured_ids):
            lanes = real_partition(ranked, pre_captured_ids)
            captured_lanes[:] = lanes
            lanes_ready.set()
            return lanes

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit and strategy.element_source is vision_src:
                vision_published.set()
            return hit

        monkeypatch.setattr(strategies_mod, "_partition_lanes", spy_partition)
        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)

        def native_hit_when_released(el, idx):
            native_started.set()
            release_native.wait(timeout=5.0)
            return "native-higher-hit"

        def ocr_by_version(frame):
            if int(frame[0, 0, 0]) == 1:
                return _ocr_hit("Submit", 10, 12)
            return _ocr_hit("Submit", 80, 90)

        first_winner = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "first-hit", thread_safe=True)
        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=native_hit_when_released)
        vision_src = _CaptureOnlySource(
            driver=shared_driver,
            capture_fn=lambda: np.full((16, 16, 3), screen_version["v"], dtype=np.uint8),
        )
        manager = _manager(
            [first_winner, native_src, vision_src],
            text_detection=_StubOCR(ocr_by_version),
            parallel_locate=True,
            locate_timeout=3.0,
        )
        gen = manager.locate("Submit")
        remaining_values: list[Any] = []

        def drain_rest():
            remaining_values.extend(r.value for r in gen)

        try:
            assert next(gen).value == "first-hit"
            assert lanes_ready.wait(timeout=5.0)
            assert native_started.wait(timeout=5.0)
            assert vision_published.wait(timeout=5.0)
            screen_version["v"] = 2
            native_lane = next(lane for lane in captured_lanes if any(s.element_source is native_src for _, s in lane.entries))
            drainer = threading.Thread(target=drain_rest)
            drainer.start()
            assert native_lane.pause_event.wait(timeout=5.0)
            release_native.set()
            drainer.join(timeout=5.0)
            assert not drainer.is_alive()
            assert remaining_values == ["native-higher-hit", (80, 90)]
        finally:
            release_native.set()
            gen.close()

    def test_cancelled_queued_lane_releases_driver_reservation(self):
        drivers = [_AuditedDriver() for _ in range(8)]
        release_natives = threading.Event()
        ninth_started = threading.Event()
        vision_0 = _CaptureOnlySource(driver=drivers[0])
        vision_0b = _CaptureOnlySource(driver=drivers[0])
        sources: list[ElementSourceInterface] = [vision_0, vision_0b]
        for i in range(1, 8):
            sources.append(
                _LocateOnlySource(
                    driver=drivers[i],
                    locate_fn=lambda el, idx, tag=i: (release_natives.wait(timeout=5.0), f"hit-{tag}")[1],
                )
            )
            sources.append(_LocateOnlySource(driver=drivers[i], locate_fn=lambda el, idx, tag=i: f"hit2-{tag}"))
        sources.append(
            _LocateOnlySource(
                driver=drivers[0],
                locate_fn=lambda el, idx: (ninth_started.set(), "late-ninth")[1],
                thread_safe=True,
            )
        )
        manager = _manager(
            sources,
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 10, 12)),
            parallel_locate=True,
            locate_timeout=2.0,
        )
        with one_capture_per_source():
            strategies_mod.screen_of(vision_0)
            strategies_mod.screen_of(vision_0b)
            gen = manager.locate("Submit")
            try:
                assert next(gen).value == (10, 12)
                assert not ninth_started.is_set()
            finally:
                gen.close()
                release_natives.set()
        frame = manager.capture_screenshot()
        assert frame.shape == (20, 20, 3)

    def test_dropped_revalidated_vision_hit_resumes_own_multi_entry_lane(self, monkeypatch):
        screen_version = {"v": 1}
        vision1_published = threading.Event()
        orig_step = StrategyManager._run_lane_step

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit and strategy.element_source is vision_1:
                vision1_published.set()
            return hit

        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)

        def ocr_fn(frame):
            tag = int(frame[0, 0, 0])
            if tag == 1:
                return _ocr_hit("Submit", 10, 12)
            if tag == 20:
                return _ocr_hit("Submit", 50, 60)
            return "", []

        first_winner = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "first-hit", thread_safe=True)
        vision_1 = _CaptureOnlySource(
            driver=_AuditedDriver(),
            capture_fn=lambda: np.full((16, 16, 3), 1 if screen_version["v"] == 1 else 2, dtype=np.uint8),
        )
        vision_2 = _CaptureOnlySource(
            driver=_AuditedDriver(),
            capture_fn=lambda: np.full((16, 16, 3), 20, dtype=np.uint8),
        )
        manager = _manager(
            [first_winner, vision_1, vision_2],
            text_detection=_StubOCR(ocr_fn),
            parallel_locate=True,
            locate_timeout=3.0,
        )
        gen = manager.locate("Submit")
        try:
            assert next(gen).value == "first-hit"
            assert vision1_published.wait(timeout=5.0)
            screen_version["v"] = 2
            assert next(gen).value == (50, 60)
        finally:
            gen.close()

    def test_parallel_retry_honors_abandoned_reservation_without_blocking_independent_driver(self):
        shared_driver = _AuditedDriver()
        independent_driver = _AuditedDriver()
        abandoned_entered = threading.Event()
        abandoned_active = threading.Event()
        release_abandoned = threading.Event()
        overlap_detected = threading.Event()
        run_count = {"n": 0}

        def shared_locate(el, idx):
            run_count["n"] += 1
            if run_count["n"] == 1:
                abandoned_active.set()
                abandoned_entered.set()
                release_abandoned.wait(timeout=5.0)
                abandoned_active.clear()
                return None
            if abandoned_active.is_set():
                overlap_detected.set()
            return "shared-retry-hit"

        independent_ready = threading.Event()

        def independent_locate(el, idx):
            if not independent_ready.is_set():
                return None
            return "independent-hit"

        shared_src = _LocateOnlySource(driver=shared_driver, locate_fn=shared_locate)
        indep_src = _LocateOnlySource(driver=independent_driver, locate_fn=independent_locate)
        manager = _manager([shared_src, indep_src], parallel_locate=True, locate_timeout=0.05)
        try:
            with pytest.raises(OpticsError) as caught:
                next(manager.locate("Submit"))
            assert caught.value.code == Code.E0201
            assert abandoned_entered.is_set()

            independent_ready.set()
            manager.locate_timeout = 2.0
            gen = manager.locate("Submit")
            try:
                assert next(gen).value == "independent-hit"
                assert not overlap_detected.is_set()
            finally:
                gen.close()
        finally:
            release_abandoned.set()

        independent_ready.clear()
        assert next(manager.locate("Submit")).value == "shared-retry-hit"
        assert not overlap_detected.is_set()

    def test_precaptured_vision_hit_revalidated_after_conflicting_native_scroll_miss(self):
        shared_driver = _AuditedDriver()
        screen_version = {"v": 1}

        def scrolling_native_miss(el, idx):
            screen_version["v"] = 2
            return None

        def ocr_by_version(frame):
            if int(frame[0, 0, 0]) == 1:
                return _ocr_hit("Submit", 10, 10)
            return _ocr_hit("Submit", 70, 80)

        native_src = _LocateOnlySource(driver=shared_driver, locate_fn=scrolling_native_miss)
        vision_src = _CaptureOnlySource(
            driver=shared_driver,
            capture_fn=lambda: np.full((16, 16, 3), screen_version["v"], dtype=np.uint8),
        )
        manager = _manager(
            [native_src, vision_src],
            text_detection=_StubOCR(ocr_by_version),
            parallel_locate=True,
        )
        result = next(manager.locate("Submit"))
        assert result.value == (70, 80)
        assert vision_src.capture_calls == 2

        indep_native = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: None, thread_safe=True)
        indep_vision = _CaptureOnlySource(
            driver=_AuditedDriver(),
            capture_fn=lambda: np.full((16, 16, 3), 1, dtype=np.uint8),
        )
        indep_mgr = _manager(
            [indep_native, indep_vision],
            text_detection=_StubOCR(ocr_by_version),
            parallel_locate=True,
        )
        indep_result = next(indep_mgr.locate("Submit"))
        assert indep_result.value == (10, 10)
        assert indep_vision.capture_calls == 1

    def test_revalidation_respects_locate_deadline_before_recapture(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(strategies_mod.time, "monotonic", lambda: now[0])
        vision_published = threading.Event()
        orig_step = StrategyManager._run_lane_step

        def spy_step(self, lane, lane_frames, rank, strategy, *args, **kwargs):
            hit = orig_step(self, lane, lane_frames, rank, strategy, *args, **kwargs)
            if hit and strategy.element_source is vision_src:
                vision_published.set()
            return hit

        monkeypatch.setattr(StrategyManager, "_run_lane_step", spy_step)

        first_winner = _LocateOnlySource(driver=_AuditedDriver(), locate_fn=lambda el, idx: "first-hit", thread_safe=True)
        vision_src = _CaptureOnlySource(
            driver=_AuditedDriver(),
            capture_fn=lambda: np.full((16, 16, 3), 1, dtype=np.uint8),
        )
        manager = _manager(
            [first_winner, vision_src],
            text_detection=_StubOCR(lambda frame: _ocr_hit("Submit", 10, 12)),
            parallel_locate=True,
            locate_timeout=0.5,
        )
        gen = manager.locate("Submit")
        try:
            assert next(gen).value == "first-hit"
            assert vision_published.wait(timeout=5.0)
            initial_captures = vision_src.capture_calls
            now[0] = 101.0
            assert list(gen) == []
            assert vision_src.capture_calls == initial_captures
        finally:
            gen.close()
