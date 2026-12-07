"""The screenshots one run saves: a time stamp per screenshot that sorts in the order they were taken, named by the lookup that drew each."""
import re
from datetime import datetime

from optics_framework.common import utils
from tests.units.fakes import Node, Phone, phone_keywords


def _clock_held_at(instant: datetime) -> type[datetime]:
    class Held(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    return Held


def test_a_run_names_its_screenshots_in_the_order_taken_and_by_the_lookup_that_drew_them(tmp_path, monkeypatch):
    # Every capture falls in one clock tick, as fast steps do on Windows' coarse clock.
    held = datetime(2001, 2, 3, 4, 5, 6)
    monkeypatch.setattr(utils, "_last_stamp", datetime.min, raising=False)
    monkeypatch.setattr(utils, "datetime", _clock_held_at(held))
    keywords = phone_keywords(Phone([Node("Submit", (10, 20)), Node("Total", (30, 40), ocr=True)]), tmp_path, ocr=True)
    steps = [
        (lambda: keywords.action_keyword.press_element("Submit"), "press_element_element_detection_result"),
        (lambda: keywords.verifier.assert_presence("Submit", "0"), "assert_elements_element_detection_result"),
        (lambda: keywords.verifier.assert_presence("Total", "0"), "assert_elements_image_detection_result"),
        (lambda: keywords.action_keyword.press_element("Total"), "press_element_image_detection_result"),
        (keywords.verifier.capture_screenshot, "capture_screenshot"),
        (lambda: keywords.action_keyword.press_element("Submit"), "press_element_element_detection_result"),
    ]
    for step, _ in steps:
        step()
    stamped = re.compile(re.escape(held.strftime("%Y-%m-%dT%H-%M-%S-")) + r"\d{6}-(?P<label>\w+)\.jpg")
    names = sorted(path.name for path in tmp_path.glob("*.jpg"))
    assert all(stamped.fullmatch(name) for name in names), names
    labels = [stamped.fullmatch(name)["label"] for name in names]
    assert [label for label in labels if label in {want for _, want in steps}] == [want for _, want in steps]
