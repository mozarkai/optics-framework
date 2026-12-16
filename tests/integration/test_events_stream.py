"""the event stream of optics serve, read over real http by one client or several."""

import asyncio
import contextlib
import json

import httpx
import pytest
from appium import webdriver as appium_webdriver

from optics_framework.common import expose_api
from optics_framework.common.session_manager import EventFeed
from tests.integration.test_workspace_stream import PHONE, _start, serving
from tests.units.fake_appium import AppiumServer

pytestmark = pytest.mark.black_box

EVENT_WAIT_S = 5


@pytest.fixture
def served(monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer({}).remote)
    with serving(expose_api.app) as url:
        session_id = _start(url, PHONE)
        yield f"{url}/v1/sessions/{session_id}"
        httpx.delete(f"{url}/v1/sessions/{session_id}/stop", timeout=60)


@contextlib.asynccontextmanager
async def streaming(http, session_url):
    """the events one client receives until it leaves."""
    async with http.stream("GET", f"{session_url}/events") as reply:
        yield (json.loads(line.removeprefix("data:")) async for line in reply.aiter_lines() if line.startswith("data:"))


async def _evaluate(http, session_url, expression):
    reply = await http.post(f"{session_url}/action", json={"mode": "keyword", "keyword": "Evaluate", "params": ["total", expression]})
    return reply.status_code


async def _read(events, count):
    async with asyncio.timeout(EVENT_WAIT_S):
        return [(await anext(events))["status"] for _ in range(count)]


async def test_every_client_gets_every_event_and_a_late_one_gets_those_sent_while_nobody_listened(served):
    async with httpx.AsyncClient(timeout=30) as http:
        before_anyone = await _evaluate(http, served, "1 + 1")
        async with streaming(http, served) as first:
            kept = await _read(first, 4)  # those of the start call's Launch App come first
            async with streaming(http, served) as second:
                beside = [await _evaluate(http, served, "2 + 2"), await _evaluate(http, served, "2 +")]
                both = [await _read(first, 4), await _read(second, 4)]
                stopped = (await http.delete(f"{served}/stop")).status_code
                async with asyncio.timeout(EVENT_WAIT_S):
                    after_stop = [[event async for event in events] for events in (first, second)]

    assert (before_anyone, kept) == (200, ["RUNNING", "SUCCESS"] * 2)
    assert (beside[0], beside[1] >= 400) == (200, True)
    assert both == [["RUNNING", "SUCCESS", "RUNNING", "FAIL"]] * 2
    assert (stopped, after_stop) == (200, [[], []])


def _drain(reader):
    return [reader.get_nowait()["n"] for _ in range(reader.qsize())]


def test_what_the_last_client_left_unread_goes_to_the_next_one():
    feed = EventFeed()
    with feed.subscribe() as first:
        with feed.subscribe() as second:
            feed.publish({"n": 1})
        feed.publish({"n": 2})
        assert (_drain(second), first.get_nowait()) == ([1], {"n": 1})
    feed.publish({"n": 3})

    with feed.subscribe() as back:
        assert _drain(back) == [2, 3]


def test_a_feed_holds_the_newest_events_only_for_a_slow_client_and_for_none():
    feed = EventFeed()
    sent = range(EventFeed.HELD_EVENTS + 5)
    for n in sent:
        feed.publish({"n": n})
    with feed.subscribe() as slow:
        kept = slow.qsize()
        for n in sent:
            feed.publish({"n": n})
        assert (kept, _drain(slow)) == (EventFeed.HELD_EVENTS, list(sent)[5:])
