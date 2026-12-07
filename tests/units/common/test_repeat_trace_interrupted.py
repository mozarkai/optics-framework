"""Regression tests for RepeatRecorder interrupted cleanup idempotency."""

import json
from types import SimpleNamespace
from xml.etree import ElementTree as ET  # nosec B405

import pytest

from optics_framework.common.error import Code
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.runner.repeat_trace import RepeatRecorder, RepeatTrace, RunningStep, TraceTarget


def _dummy_session():
    return SimpleNamespace(devices={}, driver=None)


def _start_case_and_step(recorder: RepeatRecorder) -> None:
    recorder.event(
        Event(
            entity_type=EntityType.TEST_CASE,
            entity_id="c1",
            name="Checkout",
            status=EventStatus.RUNNING,
            extra={"kind": "test", "repeat_index": "1"},
        )
    )
    recorder.event(
        Event(
            entity_type=EntityType.MODULE,
            entity_id="m1",
            name="Flow",
            status=EventStatus.RUNNING,
            extra={},
        )
    )
    recorder.event(
        Event(
            entity_type=EntityType.KEYWORD,
            entity_id="k1",
            name="Press Element",
            status=EventStatus.RUNNING,
            extra={},
        )
    )


def test_finish_interrupted_is_idempotent_across_repeated_calls_and_publish(tmp_path):
    trace = RepeatTrace(tmp_path)
    try:
        target = trace.target()
        recorder = RepeatRecorder(target, _dummy_session())
        _start_case_and_step(recorder)

        recorder.finish_interrupted()
        recorder.finish_interrupted()

        part_rows = [json.loads(line) for line in target.path.read_text(encoding="utf-8").splitlines()]
        assert [(row["record"], row["status"], row["code"]) for row in part_rows] == [
            ("step", "ERROR", Code.E0706.value),
            ("case", "ERROR", Code.E0706.value),
        ]

        suites = ET.fromstring('<testsuites><testsuite name="s"></testsuite></testsuites>')  # nosec B314
        trace.publish(suites)
        published = [json.loads(line) for line in (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [(row["record"], row["status"], row["code"]) for row in published] == [
            ("step", "ERROR", Code.E0706.value),
            ("case", "ERROR", Code.E0706.value),
        ]
    finally:
        trace.close()


def test_finish_interrupted_without_active_case_resets_step(tmp_path):
    target = TraceTarget(tmp_path / "part.jsonl", "inv2", b"k" * 32)
    recorder = RepeatRecorder(target, _dummy_session())
    recorder._step = RunningStep((("Mod", 1, "Press", 1),), 1, 0.0, None, 0.0)

    recorder.finish_interrupted()

    assert recorder._step is None
    assert not target.path.exists()


def test_finish_interrupted_clears_state_even_when_write_raises(tmp_path, monkeypatch):
    target = TraceTarget(tmp_path / "part.jsonl", "inv3", b"k" * 32)
    recorder = RepeatRecorder(target, _dummy_session())
    _start_case_and_step(recorder)

    def fail_write(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(recorder, "_write", fail_write)

    with pytest.raises(OSError, match="disk full"):
        recorder.finish_interrupted()

    assert recorder._step is None
    assert recorder._case is None


def test_completed_case_interrupted_mid_write_does_not_emit_duplicate_case_on_cleanup(tmp_path, monkeypatch):
    target = TraceTarget(tmp_path / "part.jsonl", "inv4", b"k" * 32)
    recorder = RepeatRecorder(target, _dummy_session())
    recorder.event(
        Event(
            entity_type=EntityType.TEST_CASE,
            entity_id="c1",
            name="Checkout",
            status=EventStatus.RUNNING,
            extra={"kind": "test"},
        )
    )

    def abort_write(*_args, **_kwargs):
        raise KeyboardInterrupt("aborted")

    monkeypatch.setattr(recorder, "_write", abort_write)
    end_event = Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="c1",
        name="Checkout",
        status=EventStatus.PASS,
        extra={"kind": "test"},
    )
    with pytest.raises(KeyboardInterrupt, match="aborted"):
        recorder.event(end_event)

    assert recorder._case is None
    recorder.finish_interrupted()
    assert not target.path.exists()
