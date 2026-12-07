"""Tests for zero-config EventSDK local capture and thread-safe event buffering."""

from collections import Counter
import threading

import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK

pytestmark = pytest.mark.white_box


def test_capture_event_works_without_event_attributes_json(caplog, monkeypatch):
    sdk = EventSDK(ConfigHandler(Config()))
    printed: list[dict] = []
    monkeypatch.setattr(sdk, "print_event", printed.append)

    with caplog.at_level("WARNING"):
        sdk.capture_event("login_started", step="tap")
        sdk.capture_event_with_time_input("login_done", "2026-12-07T17:00:00+05:30")
        sdk.send_all_events()

    assert [ev["eventName"] for ev in printed] == ["login_started", "login_done"]
    assert sdk.all_events == []
    assert not any(rec.levelname in ("WARNING", "ERROR") for rec in caplog.records)


def test_concurrent_capture_and_realtime_flush_is_thread_safe(monkeypatch):
    sdk = EventSDK(ConfigHandler(Config()))
    monkeypatch.setattr(sdk, "print_event", lambda _ev: None)
    sent_batches: list[list[dict]] = []
    batch_lock = threading.Lock()

    def record_batch(batch):
        with batch_lock:
            sent_batches.append(list(batch))
        return True

    monkeypatch.setattr(sdk, "send_batch_events", record_batch)

    class _ImmediateTimer:
        def __init__(self, _interval, fn, args=()):
            self.fn = fn
            self.args = args

        def start(self):
            self.fn(*self.args)

    monkeypatch.setattr("optics_framework.common.eventSDK.threading.Timer", _ImmediateTimer)

    def worker(idx: int) -> None:
        for step in range(25):
            sdk.capture_event(f"ev_{idx}_{step}")
            if step % 5 == 0:
                sdk.send_real_time_events(0)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sdk.send_real_time_events(0)

    actual_names = [ev["eventName"] for batch in sent_batches for ev in batch] + [
        ev["eventName"] for ev in sdk.all_events
    ]
    expected_names = [f"ev_{idx}_{step}" for idx in range(4) for step in range(25)]
    total = sum(len(batch) for batch in sent_batches) + len(sdk.all_events)
    assert total == 100
    assert Counter(actual_names) == Counter(expected_names)


def test_realtime_timer_start_failure_restores_detached_batch(monkeypatch):
    sdk = EventSDK(ConfigHandler(Config()))
    monkeypatch.setattr(sdk, "print_event", lambda _ev: None)

    class _BrokenTimer:
        def __init__(self, _interval, _fn, args=()):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr("optics_framework.common.eventSDK.threading.Timer", _BrokenTimer)
    sdk.capture_event("first_event")
    sdk.send_real_time_events(0)
    sdk.capture_event("second_event")

    assert [ev["eventName"] for ev in sdk.all_events] == ["first_event", "second_event"]
