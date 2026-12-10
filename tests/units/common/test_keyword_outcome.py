import json

import pytest

from optics_framework.common import keyword_outcome
from optics_framework.common.keyword_outcome import Outcome, TimingRecord


@pytest.mark.parametrize(("lookup_s", "timing", "extra"), [
    ({"Text": 1.0}, {"lookup": 1.0, "click": 0.1, "cpu": 0.3},
     {"lookup_times": {"Text": 1.0}, "timing_times": {"lookup": 1.0, "click": 0.1, "cpu": 0.3}}),
    ({}, {"click": 0.1, "cpu": 0.3}, {"timing_times": {"click": 0.1, "cpu": 0.3}}),
    ({}, {"cpu": 0.3}, {}),
    ({}, {"cpu": 0.3, "ocr_reused": 0.2, "ocr_overlap": 0.15},
     {"timing_times": {"ocr_reused": 0.2, "ocr_overlap": 0.15}}),
    ({}, {}, {}),
])
def test_event_extra_never_emits_a_lone_cpu(lookup_s, timing, extra):
    outcome = Outcome(lookup_s=dict(lookup_s), timing=TimingRecord(**timing))
    assert {k: json.loads(v) for k, v in outcome.event_extra().items()} == extra


def test_nested_lookup_attempt_counts_lookup_once(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(keyword_outcome.time, "monotonic", lambda: now[0])

    with keyword_outcome.capture() as outcome:
        with keyword_outcome.lookup_attempt():
            now[0] = 2.0
            with keyword_outcome.lookup_attempt():
                now[0] = 3.0
                with keyword_outcome.click_phase():
                    now[0] = 4.0
            now[0] = 5.0

    assert outcome.timing.lookup == 4.0
    assert outcome.timing.click == 1.0
