import asyncio
import io

from optics_framework.common import locator_health
from optics_framework.common.events import Event, EventStatus
from optics_framework.common.keyword_outcome import LocatorUse, Missed
from optics_framework.common.runner.event_stream import EventStreamPrinter, OutputMode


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


def test_a_name_the_stream_cannot_encode_gets_a_replacement():
    stream = _Stream(encoding="cp1252")
    printer = EventStreamPrinter(OutputMode.PLAIN, stream)
    asyncio.run(printer.on_event(Event(entity_type="keyword", entity_id="k", name="Tap ✓", status=EventStatus.PASS)))
    assert 'keyword "Tap ?"' in stream.getvalue()


def test_a_non_breaking_space_in_a_failure_stays_visible(monkeypatch):
    stream = _Stream()
    printer = EventStreamPrinter(OutputMode.PLAIN, stream)
    failure = Event(
        entity_type="keyword", entity_id="k", name="Assert Text", status=EventStatus.FAIL,
        message="shows 'Price:\u00a0\u20b91,299.00' but expected 'Price: \u20b91,299.00'.", code="E0401",
    )
    asyncio.run(printer.on_event(failure))
    assert "Price:\\u00a0" in stream.getvalue()


def test_plain_stream_appends_fallback_rescue_details():
    stream = _Stream()
    printer = EventStreamPrinter(OutputMode.PLAIN, stream)
    rescued = locator_health.step_extra([
        LocatorUse("sign_in", "css=#new", 2, 2, (Missed("css=#old", 1, "E0201", 1.5),)),
    ])
    asyncio.run(printer.on_event(Event(
        entity_type="keyword", entity_id="k", name="Press Element", status=EventStatus.PASS, extra=rescued,
    )))
    assert "${sign_in} passed on 'css=#new' (locator 2 of 2) after 'css=#old' missed (1.5s)" in stream.getvalue()
