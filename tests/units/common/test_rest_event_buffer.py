"""Exercise event retention with absent and slow consumers."""
import json
from types import SimpleNamespace

import pytest

from optics_framework.common.expose_api import event_generator
from optics_framework.common.session_manager import RestEventBuffer
from optics_framework.common.server_ops import rest_event_capacity


@pytest.mark.asyncio
async def test_oldest_events_are_evicted_without_blocking():
    buffer = RestEventBuffer(2)
    for number in range(100):
        buffer.put_nowait({"number": number})
    assert buffer.qsize() == 2
    assert buffer.take_dropped() == 98
    assert await buffer.get() == {"number": 98}
    assert await buffer.get() == {"number": 99}
    assert buffer.take_dropped() == 0


@pytest.mark.asyncio
async def test_sse_notifies_about_overflow_before_retained_events():
    buffer = RestEventBuffer(1)
    other = RestEventBuffer(1)
    other.put_nowait({"other": True})
    buffer.put_nowait({"number": 1})
    buffer.put_nowait({"number": 2})
    session = SimpleNamespace(session_id="session", event_queue=buffer)
    stream = event_generator(session)
    try:
        notice = await anext(stream)
        assert notice["event"] == "overflow"
        assert json.loads(notice["data"]) == {"dropped": 1}
        event = await anext(stream)
        assert json.loads(event["data"]) == {"number": 2}
        assert await other.get() == {"other": True}
        buffer.close()
        buffer.put_nowait({"number": 3})
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert buffer.qsize() == 0
    finally:
        await stream.aclose()


@pytest.mark.parametrize("value", ["0", "-1", "100001", "invalid"])
def test_operator_capacity_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("OPTICS_REST_EVENT_CAPACITY", value)
    with pytest.raises(ValueError, match="OPTICS_REST_EVENT_CAPACITY"):
        rest_event_capacity()


def test_operator_capacity_is_configurable(monkeypatch):
    monkeypatch.setenv("OPTICS_REST_EVENT_CAPACITY", "32")
    assert rest_event_capacity() == 32


def test_operator_capacity_default(monkeypatch):
    monkeypatch.delenv("OPTICS_REST_EVENT_CAPACITY", raising=False)
    assert rest_event_capacity() == 1024
