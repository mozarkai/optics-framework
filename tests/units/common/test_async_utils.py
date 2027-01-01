from concurrent.futures import Future
from contextlib import closing
from unittest.mock import Mock

import pytest

from optics_framework.common import async_utils
from optics_framework.common.error import Code, OpticsError


async def _driver_call():
    return "finished"


@pytest.fixture
def pending_driver_call(monkeypatch):
    future = Future()
    monkeypatch.setattr(async_utils, "_get_or_create_persistent_loop", Mock())
    monkeypatch.setattr(async_utils.asyncio, "run_coroutine_threadsafe", Mock(return_value=future))
    with closing(_driver_call()) as coro:
        yield coro, future


def test_interrupt_cancels_the_pending_driver_call(monkeypatch, pending_driver_call):
    coro, future = pending_driver_call
    interrupt = KeyboardInterrupt()
    monkeypatch.setattr(future, "result", Mock(side_effect=interrupt))

    with pytest.raises(KeyboardInterrupt) as raised:
        async_utils.run_async(coro, timeout=1)

    assert raised.value is interrupt
    assert future.cancelled()


def test_timeout_cancels_the_pending_driver_call(monkeypatch, pending_driver_call):
    coro, future = pending_driver_call
    monkeypatch.setattr(future, "result", Mock(side_effect=TimeoutError))

    with pytest.raises(OpticsError) as raised:
        async_utils.run_async(coro, timeout=1)

    assert raised.value.code == Code.E0102
    assert future.cancelled()


def test_completed_driver_call_returns_its_result(pending_driver_call):
    coro, future = pending_driver_call
    future.set_result("finished")

    assert async_utils.run_async(coro, timeout=1) == "finished"
    assert not future.cancelled()
