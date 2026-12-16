"""Concurrency contracts for the ``optics serve`` keyword executor."""
import asyncio
import threading

import pytest

from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.execution import run_keyword_method


class _BlockingKeyword:
    def __init__(self):
        self.first_started = threading.Event()
        self.release_first = threading.Event()
        self.invocations: list[str] = []
        self.thread_ids: list[int] = []

    def block(self, marker: str):
        self.invocations.append(marker)
        self.thread_ids.append(threading.get_ident())
        if marker == "first":
            self.first_started.set()
            assert self.release_first.wait(timeout=1)
        return marker


def test_keyword_execution_uses_a_thread_and_serializes_per_session(driverless_session):
    async def run():
        main_thread_id = threading.get_ident()
        session = driverless_session()
        keyword = _BlockingKeyword()
        first = asyncio.create_task(run_keyword_method(session, "block", keyword.block, ["first"], HealRecord()))

        await asyncio.wait_for(asyncio.to_thread(keyword.first_started.wait), timeout=0.5)
        second = asyncio.create_task(run_keyword_method(session, "block", keyword.block, ["second"], HealRecord()))
        done, _ = await asyncio.wait({second}, timeout=0.05)

        assert not done
        assert keyword.invocations == ["first"]
        keyword.release_first.set()
        assert await asyncio.gather(first, second) == ["first", "second"]
        assert all(thread_id != main_thread_id for thread_id in keyword.thread_ids)

    asyncio.run(run())


class _HealingBlockingKeyword:
    def __init__(self):
        self.first_started = threading.Event()
        self.release_first = threading.Event()
        self.invocations: list[str] = []
        self.current: HealRecord | None = None

    def heal(self, marker: str):
        self.invocations.append(marker)
        if marker == "first":
            self.first_started.set()
            assert self.release_first.wait(timeout=2)
            assert self.current is not None
            self.current.put({"summary": "healed first", "suggested_steps": []})
        return marker


def test_a_cancelled_attempt_keeps_the_lock_until_its_worker_finishes(driverless_session):
    async def run():
        session = driverless_session()
        keyword = _HealingBlockingKeyword()
        first_heals = HealRecord()
        keyword.current = first_heals
        first = asyncio.create_task(run_keyword_method(session, "heal", keyword.heal, ["first"], first_heals))

        await asyncio.wait_for(asyncio.to_thread(keyword.first_started.wait), timeout=0.5)
        first.cancel()
        for _ in range(50):
            # Cancel again and again while the first attempt drains its worker: a further
            # cancellation must not break the drain and release the lock early.
            first.cancel()
            await asyncio.sleep(0)
        second_heals = HealRecord()
        second = asyncio.create_task(run_keyword_method(session, "heal", keyword.heal, ["second"], second_heals))
        done, _ = await asyncio.wait({second}, timeout=0.05)

        # The cancelled attempt's thread is still running: it keeps the session lock, so the
        # next attempt cannot start (and cannot be handed the first attempt's heal) yet.
        assert not done
        assert keyword.invocations == ["first"]
        keyword.release_first.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await second == "second"
        assert second_heals.pop() is None

    asyncio.run(run())
