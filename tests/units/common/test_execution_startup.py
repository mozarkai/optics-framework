import asyncio
from types import SimpleNamespace

import pytest

from optics_framework.common import execution
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EventManager


@pytest.mark.asyncio
async def test_rejected_runner_does_not_start_an_event_worker(monkeypatch):
    manager = EventManager()
    session = SimpleNamespace(test_cases={"test": {}}, driver=None, devices={})
    engine = execution.ExecutionEngine(SimpleNamespace(get_session=lambda _sid: session))
    params = execution.ExecutionParams(mode="batch", runner_type="unknown", output="none")
    monkeypatch.setattr(execution, "get_event_manager", lambda _sid: manager)
    monkeypatch.setattr(execution, "build_keywords", lambda *_args: SimpleNamespace(keyword_map={}))

    before = asyncio.all_tasks()
    try:
        with pytest.raises(OpticsError) as raised:
            await engine.execute(params)

        assert raised.value.code == Code.E0601
        assert not (asyncio.all_tasks() - before)
    finally:
        manager.stop()
        await asyncio.sleep(0)
