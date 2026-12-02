"""A session's events reach its subscribers on every run, whichever event loop the run is on."""
import asyncio
import logging

from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.events import EntityType, EventManager, EventSubscriber, get_event_manager
from tests.units.fake_appium import AppiumServer


class _Recorder(EventSubscriber):
    def __init__(self):
        self.messages = []

    async def on_event(self, event):
        if event.entity_type == EntityType.EXECUTION:
            self.messages.append(event.message)


def test_each_keyword_request_delivers_its_events_even_though_each_request_runs_on_its_own_loop(monkeypatch, caplog):
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer({"current_package": "in.app"}).remote)
    # without a context manager the test client runs every request on an event loop of its own
    client = TestClient(expose_api.app)
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}
    resp = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}], "elements_sources": []})
    assert resp.status_code == 200, resp.text
    session_id = resp.json()["session_id"]
    recorder = _Recorder()
    get_event_manager(session_id).subscribe("recorder", recorder)

    try:
        with caplog.at_level(logging.ERROR, logger="optics.internal"):
            for _ in range(2):
                resp = client.post(f"/v1/sessions/{session_id}/action",
                                   json={"mode": "keyword", "keyword": "Evaluate", "params": ["total", "1 + 1"]})
                assert resp.status_code == 200, resp.text
        # read before stop, which runs a keyword of its own
        delivered = [m for m in recorder.messages if m.startswith("Starting")]
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")

    assert delivered == ["Starting keyword execution"] * 2
    assert [r.getMessage() for r in caplog.records if r.module == "events" and r.levelno >= logging.ERROR] == []


class _FailingQueue(asyncio.Queue):
    def __init__(self):
        super().__init__()
        self.gets = 0

    async def get(self):
        self.gets += 1
        if self.gets > 100:  # a regression spins here; end it so the test fails instead of hanging
            raise asyncio.CancelledError
        raise RuntimeError("the queue is bound to a different event loop")


def test_a_failing_event_queue_stops_the_processor_with_one_error_and_frees_the_loop(caplog):
    queue = _FailingQueue()

    async def run():
        manager = EventManager()
        manager.start()
        manager.event_queue = queue  # read by the processor on its first turn
        for _ in range(3):  # give the processor its turns; a spinning one would never hand them back
            await asyncio.sleep(0)
        manager.shutdown()

    with caplog.at_level(logging.ERROR, logger="optics.internal"):
        asyncio.run(run())

    assert queue.gets == 1
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "Event processing stopped, the event queue failed: the queue is bound to a different event loop"
    ]
