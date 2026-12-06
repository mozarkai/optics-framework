"""The screenshots one run saves: one time stamp that sorts in the order they were taken, named by the lookup that drew each."""
import re
from datetime import datetime, timedelta
from itertools import count

import pytest

from optics_framework.common import utils

from tests.units.fakes import Node, Phone, phone_keywords

CAPTURE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{6}-(?P<label>\w+)\.jpg$")


@pytest.mark.parametrize("clock_step", [timedelta(0), timedelta(microseconds=-1)], ids=["same-time", "backwards"])
def test_a_run_names_its_screenshots_with_one_stamp_and_the_lookup_that_drew_them(tmp_path, monkeypatch, clock_step):
    start = datetime(2026, 1, 1, 12)
    ticks = count()
    monkeypatch.setattr(utils, "_capture_clock", utils._CaptureClock(lambda: start + clock_step * next(ticks)))
    keywords = phone_keywords(Phone([Node("Submit", (10, 20)), Node("Total", (30, 40), ocr=True)]), tmp_path, ocr=True)
    steps = [
        (lambda: keywords.action_keyword.press_element("Submit"), "press_element_element_detection_result"),
        (lambda: keywords.verifier.assert_presence("Submit", "0"), "assert_elements_element_detection_result"),
        (lambda: keywords.verifier.assert_presence("Total", "0"), "assert_elements_image_detection_result"),
        (lambda: keywords.action_keyword.press_element("Total"), "press_element_image_detection_result"),
        (keywords.verifier.capture_screenshot, "capture_screenshot"),
        (keywords.verifier.capture_screenshot, "capture_screenshot"),
    ]
    for step, _ in steps:
        step()
    names = sorted(path.name for path in tmp_path.glob("*.jpg"))
    assert all(CAPTURE.match(name) for name in names), names
    labels = [CAPTURE.match(name)["label"] for name in names]
    assert [label for label in labels if label in {want for _, want in steps}] == [want for _, want in steps]
