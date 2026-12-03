import asyncio
import io
import json
import sys

import pytest

from optics_framework.common.events import Event, EventStatus
from optics_framework.common.runner.event_stream import EventStreamPrinter, OutputMode, output_mode_for


class _Stream(io.StringIO):
    def __init__(self, tty=False, encoding="utf-8"):
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    @property
    def encoding(self):
        return self._encoding

    def isatty(self):
        return self._tty

    def write(self, text):
        text.encode(self._encoding)
        return super().write(text)


@pytest.mark.parametrize(("output", "use_printer", "tty", "expected"), [
    (None, True, True, OutputMode.TREE),
    (None, True, False, OutputMode.PLAIN),
    (None, False, True, OutputMode.NONE),
    (OutputMode.JSONL, False, True, OutputMode.JSONL),
])
def test_the_mode_follows_the_terminal_unless_chosen(monkeypatch, output, use_printer, tty, expected):
    monkeypatch.setattr(sys, "stdout", _Stream(tty=tty))
    assert output_mode_for(output, use_printer) is expected


def test_a_name_the_stream_cannot_encode_gets_a_replacement():
    stream = _Stream(encoding="cp1252")
    printer = EventStreamPrinter(OutputMode.PLAIN, stream)
    asyncio.run(printer.on_event(Event(entity_type="keyword", entity_id="k", name="Tap ✓", status=EventStatus.PASS)))
    assert 'keyword "Tap ?"' in stream.getvalue()


def _keyword_event(status=EventStatus.PASS, lookups=None, message=""):
    extra = {"lookup_times": json.dumps(lookups)} if lookups else {}
    return Event(
        entity_type="keyword", entity_id="k", name="Press Element", status=status, elapsed=1.5, message=message, extra=extra,
    )


def _printed(mode, event):
    stream = _Stream()
    asyncio.run(EventStreamPrinter(mode, stream).on_event(event))
    return stream.getvalue().strip()


def test_a_plain_line_lists_each_strategy_that_looked():
    line = _printed(OutputMode.PLAIN, _keyword_event(lookups={"Text": 0.4123, "OCR": 1.02}))
    assert line.endswith('keyword "Press Element" (1.5s) lookup Text 0.412s, OCR 1.020s')


def test_a_failed_plain_line_keeps_its_reason_after_the_lookups():
    line = _printed(OutputMode.PLAIN, _keyword_event(EventStatus.FAIL, {"Text": 3.0}, message="not found"))
    assert line.endswith("(1.5s) lookup Text 3.000s: not found")


def test_a_plain_line_with_no_lookup_is_unchanged():
    assert "lookup" not in _printed(OutputMode.PLAIN, _keyword_event())


def test_a_jsonl_line_keeps_the_lookups_in_extra_as_junit_gets_them():
    line = json.loads(_printed(OutputMode.JSONL, _keyword_event(lookups={"Text": 0.4123, "OCR": 1.02})))
    assert json.loads(line["extra"]["lookup_times"]) == {"Text": 0.4123, "OCR": 1.02}


def test_a_jsonl_line_with_no_lookup_has_no_field():
    assert "lookup_times" not in json.loads(_printed(OutputMode.JSONL, _keyword_event()))["extra"]
