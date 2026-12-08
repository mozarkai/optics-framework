import asyncio
import io

from optics_framework.common.events import Event, EventStatus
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
