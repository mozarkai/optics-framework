"""A device whose worker dies with a test case in flight: the case is an ERROR, whatever order the events arrive in."""

from __future__ import annotations

from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.helper.device_pool import _crashed_case_events


def _case(status: EventStatus, code: str | None = None) -> Event:
    return Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="case-id",
        name="Long",
        status=status,
        code=code,
        extra={"device": "PH1", "kind": "test"},
    )


def test_a_case_that_failed_before_its_device_died_is_an_error():
    held = [_case(EventStatus.RUNNING), _case(EventStatus.FAIL, "E0401")]

    events = _crashed_case_events(held, "Long", "PH1", 1)

    assert [(event.status, event.code) for event in events] == [
        (EventStatus.RUNNING, None),
        (EventStatus.ERROR, "E0701"),
    ]
    assert events[1].message == "PH1: its process ended with code 1"


def test_a_case_that_passed_before_its_device_died_keeps_its_verdict():
    held = [_case(EventStatus.PASS)]

    assert _crashed_case_events(held, "Long", "PH1", 1) == held


def test_another_cases_failure_is_left_alone():
    held = [_case(EventStatus.FAIL, "E0401")]

    assert _crashed_case_events(held, "Quick A", "PH1", 1) == held
