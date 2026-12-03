import asyncio
from unittest.mock import MagicMock, patch

import pytest

from optics_framework.common.events import Event, EventManager, EventStatus, EventSubscriber
from optics_framework.common.execution import ExecutionEngine


class _BarrierSubscriber(EventSubscriber):
    """Async subscriber that pauses on an asyncio.Event barrier before completing."""

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self.started = started
        self.release = release
        self.delivered: list[str] = []
        self.closed = False

    async def on_event(self, event: Event) -> None:
        self.started.set()
        await self.release.wait()
        self.delivered.append(event.name)

    def close(self) -> None:
        self.closed = True


class _FailingSubscriber(EventSubscriber):
    """Subscriber that raises an exception on every event."""

    async def on_event(self, event: Event) -> None:
        raise RuntimeError(f"boom on {event.name}")


class _RecordingSubscriber(EventSubscriber):
    """Subscriber that records delivered event names."""

    def __init__(self) -> None:
        self.delivered: list[str] = []

    async def on_event(self, event: Event) -> None:
        self.delivered.append(event.name)


def _make_engine(drain_timeout_s: float = 5.0) -> ExecutionEngine:
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine._event_drain_timeout_s = drain_timeout_s
    return engine


@pytest.mark.asyncio
async def test_drain_waits_for_in_flight_async_subscriber_before_shutdown():
    """Normal shutdown must not close subscribers while the last event is still in flight."""
    manager = EventManager()
    started = asyncio.Event()
    release = asyncio.Event()
    subscriber = _BarrierSubscriber(started, release)
    manager.subscribe("barrier", subscriber)
    manager.start()

    await manager.publish_event(
        Event(entity_type="execution", entity_id="1", name="final", status=EventStatus.PASS)
    )
    await started.wait()

    # Queue is empty (item was already removed by get()), but subscriber is still awaiting.
    assert manager.event_queue.qsize() == 0

    engine = _make_engine(drain_timeout_s=5.0)
    drain_task = asyncio.create_task(engine._drain_events_and_shutdown(manager))
    try:
        await asyncio.sleep(0)
        assert not drain_task.done()
        assert not subscriber.closed
    finally:
        release.set()
    await drain_task

    assert subscriber.delivered == ["final"]
    assert subscriber.closed is True


@pytest.mark.asyncio
async def test_failing_subscriber_does_not_block_other_subscribers_or_join():
    """A subscriber raising an exception must not block subsequent subscribers or queue.join()."""
    manager = EventManager()
    failing = _FailingSubscriber()
    recording = _RecordingSubscriber()
    manager.subscribe("failing", failing)
    manager.subscribe("recording", recording)
    manager.start()

    await manager.publish_event(
        Event(entity_type="execution", entity_id="1", name="evt-1", status=EventStatus.RUNNING)
    )

    engine = _make_engine(drain_timeout_s=5.0)
    await engine._drain_events_and_shutdown(manager)

    assert recording.delivered == ["evt-1"]


@pytest.mark.asyncio
async def test_drain_timeout_logs_warning_and_still_calls_shutdown():
    """When drain times out, a warning is logged and event_manager.shutdown() is still called."""
    manager = EventManager()
    started = asyncio.Event()
    never_released = asyncio.Event()
    subscriber = _BarrierSubscriber(started, never_released)
    manager.subscribe("slow", subscriber)
    manager.start()

    await manager.publish_event(
        Event(entity_type="execution", entity_id="1", name="stuck", status=EventStatus.RUNNING)
    )
    await started.wait()

    engine = _make_engine(drain_timeout_s=0.05)
    with patch("optics_framework.common.execution.internal_logger") as mock_logger:
        mock_shutdown = MagicMock(wraps=manager.shutdown)
        manager.shutdown = mock_shutdown
        await engine._drain_events_and_shutdown(manager)

    mock_logger.warning.assert_called_once()
    warning_msg = mock_logger.warning.call_args[0][0]
    assert "Event drain timed out" in warning_msg
    mock_shutdown.assert_called_once()
    assert subscriber.closed is True


@pytest.mark.asyncio
async def test_cancellation_during_dispatch_calls_task_done():
    """Cancelling _process_events while an event is in flight must still call task_done()."""
    manager = EventManager()
    started = asyncio.Event()
    never_released = asyncio.Event()
    subscriber = _BarrierSubscriber(started, never_released)
    manager.subscribe("barrier", subscriber)
    manager.start()

    await manager.publish_event(
        Event(entity_type="execution", entity_id="1", name="in-flight", status=EventStatus.RUNNING)
    )
    await started.wait()

    # Cancel the consumer task while subscriber.on_event is awaiting.
    assert manager._process_task is not None
    manager._process_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await manager._process_task

    # task_done() must have been called in finally, so queue.join() completes immediately.
    await asyncio.wait_for(manager.event_queue.join(), timeout=1.0)
