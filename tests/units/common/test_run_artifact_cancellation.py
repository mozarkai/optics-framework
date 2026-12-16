import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from optics_framework.common.events import EventManager
from optics_framework.common.execution import BatchExecutor
from optics_framework.common.session_manager import Session


@pytest.mark.asyncio
async def test_cancelled_batch_finalizes_artifacts_acquired_by_worker(monkeypatch):
    started, release = Event(), Event()
    finished = []
    session = object.__new__(Session)
    session.test_cases = {"test": {}}
    session.session_id = "cancelled-artifact-start"

    def acquire(finalizers):
        started.set()
        if release.wait(5):
            finalizers.append(lambda failed: finished.append(failed) or [])

    monkeypatch.setattr(session, "_start_driver_artifacts", acquire)
    executor = BatchExecutor(session.test_cases, EventManager())
    task = asyncio.create_task(executor.execute(session, SimpleNamespace()))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert finished == [True]
