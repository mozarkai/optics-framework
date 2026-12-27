"""The screenshots one run saves: a time stamp per screenshot that sorts in the order they were taken, named by the lookup that drew each."""
import re
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from optics_framework.api import audio_keyword

from optics_framework.common import utils
from optics_framework.common.audio_recorder import Clip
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
    monkeypatch.setattr(utils, "_last_stamp", datetime.min)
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


def test_audio_captures_keep_both_wavs_and_sort_with_other_captures(tmp_path, monkeypatch):
    held = datetime(2001, 2, 3, 4, 5, 6)
    clock = _clock_held_at(held)
    monkeypatch.setattr(utils, "_last_stamp", datetime.min)
    monkeypatch.setattr(utils, "datetime", clock)
    monkeypatch.setattr(audio_keyword, "datetime", clock, raising=False)
    clips = [Clip(np.full(16000, volume), 16000, 0.0) for volume in (0.0, 0.0001)]
    remaining = iter(clips)
    recorder = SimpleNamespace(buffer_s=10, clock=lambda: 1.0, clip=lambda *_: next(remaining))
    audio = SimpleNamespace(recording=object(), recorder=recorder, start=lambda: None)
    session = SimpleNamespace(audio=audio, config=SimpleNamespace(capture_dir=str(tmp_path)))
    keywords = audio_keyword.AudioKeyword(SimpleNamespace(session=session, get_driver=lambda: None))

    keywords.assert_silence(duration="0.2")
    utils.save_page_source_file("<root/>", "page", str(tmp_path))
    keywords.assert_silence(duration="0.2")

    captures = sorted(tmp_path.iterdir())
    assert [p.suffix for p in captures] == [".wav", ".xml", ".wav"]
    assert all(p.name.startswith("2001-02-03T04-05-06-") for p in captures)
    assert [p.read_bytes() for p in captures if p.suffix == ".wav"] == [clip.wav() for clip in clips]
