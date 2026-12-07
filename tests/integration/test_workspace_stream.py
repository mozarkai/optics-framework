"""optics serve's workspace stream, read over real HTTP as a browser page reads it."""

import contextlib
import json
import pathlib
import threading
import time

import httpx
import pytest
import uvicorn
from appium import webdriver as appium_webdriver

from optics_framework.common import expose_api
from tests.units.fake_appium import AppiumServer

pytestmark = pytest.mark.black_box

FORM = (pathlib.Path(__file__).parent / "web_fixture" / "state.html").as_uri()
FRAME_WAIT_S = 6  # a heartbeat, the only other thing a quiet stream sends, comes every 15 s
QUIET_S = 3  # six polls of an unchanged screen
HOLD_S = 3  # how long a phone's first page source read waits for a second read to start beside it
PHONE = {"driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": {
    "platformName": "Android", "appPackage": "com.example.app"}}}], "elements_sources": ["appium_page_source"]}
PAGE = ("<hierarchy><android.widget.Button class='android.widget.Button' text='Pay' resource-id='pay' "
        "clickable='true' enabled='true' displayed='true' bounds='[0,0][200,80]'/></hierarchy>")


@contextlib.contextmanager
def serving(app):
    """``app`` on a free port over real HTTP, where a stream's events arrive as they are sent; TestClient only hands
    a reply over once it has ended. No lifespan, so stopping it ends none of the sessions a TestClient started.
    A step sent beside a stream goes to it too, as to ``optics serve``: a session's lock and queues belong to the
    one event loop that serves it, and a TestClient runs its own."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def screens(url, session_id, seconds, opened=None, first_frame=None):
    """The screens the session's workspace stream sends one new subscriber in its first ``seconds``."""
    sent = []
    deadline = time.monotonic() + seconds
    try:
        with httpx.stream("GET", f"{url}/v1/sessions/{session_id}/workspace/stream", params={"interval_ms": 500},
                          timeout=httpx.Timeout(10, read=seconds)) as reply:
            if opened is not None:
                opened.set()
            for line in reply.iter_lines():
                event = json.loads(line.removeprefix("data:")) if line.startswith("data:") else {}
                if "elements" in event:
                    sent.append(event)
                    if first_frame is not None and len(sent) == 1:
                        first_frame.set()
                if time.monotonic() >= deadline:
                    break
    except httpx.ReadTimeout:
        pass
    return sent


def first_frame(url, session_id):
    """The first screen the session's workspace stream sends a new subscriber, or None if none comes in time."""
    sent = screens(url, session_id, FRAME_WAIT_S)
    return sent[0] if sent else None


def _start(url, body):
    started = httpx.post(f"{url}/v1/sessions/start", json=body, timeout=60)
    assert started.status_code == 200, started.text
    return started.json()["session_id"]


def _step(url, session_id, keyword, *params):
    return httpx.post(f"{url}/v1/sessions/{session_id}/action", timeout=60,
                      json={"mode": "keyword", "keyword": keyword, "params": list(params)})


def test_every_subscriber_gets_the_screen_when_it_joins(monkeypatch, chromium):
    """A second tab and a reconnect each get the current screen at once, though the screen has not changed."""
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with serving(expose_api.app) as url:
        session_id = _start(url, {
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_page_source", "playwright_find_element", "playwright_screenshot"],
        })
        try:
            launched = _step(url, session_id, "Launch App", FORM)
            assert launched.status_code == 200, launched.text
            first = screens(url, session_id, QUIET_S)
            # The first subscriber stays on the stream while a second one joins, as a second tab does.
            held, opened = [], threading.Event()
            holder = threading.Thread(target=lambda: held.extend(screens(url, session_id, 2 * QUIET_S, opened)), daemon=True)
            holder.start()
            opened.wait(10)
            beside = screens(url, session_id, QUIET_S)
            holder.join(timeout=2 * QUIET_S + 10)
            # And once it has left, it subscribes again, as EventSource does after a dropped connection.
            again = screens(url, session_id, QUIET_S)
            # An open subscriber also receives one update when the screen actually changes.
            updated, got_first = [], threading.Event()
            updater = threading.Thread(
                target=lambda: updated.extend(screens(url, session_id, 2 * QUIET_S, first_frame=got_first)),
                daemon=True,
            )
            updater.start()
            assert got_first.wait(10), "open subscriber never received its first frame"
            # A checkbox is painted once; a text field's focus ring is painted in two steps, which are two changes.
            ticked = _step(url, session_id, "Press Element", "css=#terms")
            assert ticked.status_code == 200, ticked.text
            updater.join(timeout=2 * QUIET_S + 10)
        finally:
            httpx.delete(f"{url}/v1/sessions/{session_id}/stop", timeout=60)

    # The screen does not change, so each subscriber gets it once: at once, and not again on every poll.
    sent = {"first": first, "held": held, "beside": beside, "again": again}
    assert {name: len(frames) for name, frames in sent.items()} == dict.fromkeys(sent, 1)
    assert len({frames[0]["screenshot"] for frames in sent.values()}) == 1
    assert all("City" in json.dumps(frames[0]["elements"]) for frames in sent.values())
    assert len(updated) == 2
    assert updated[0]["screenshot"] != updated[1]["screenshot"]


class PageReads:
    """The phone's answer to a page source read: the first read waits up to ``HOLD_S`` for another to start beside
    it, and ``most`` is the most reads that were on the phone at once."""

    def __init__(self):
        self.counting, self.inside, self.most = threading.Lock(), 0, 0
        self.first, self.beside = threading.Event(), threading.Event()

    def __call__(self, *_):
        with self.counting:
            self.inside += 1
            self.most = max(self.most, self.inside)
            holds = not self.first.is_set()
            self.first.set()
            if self.inside > 1:
                self.beside.set()
        try:
            if holds:
                self.beside.wait(HOLD_S)
            return PAGE
        finally:
            with self.counting:
                self.inside -= 1


def events(url, session_id, count, opened):
    """The first ``count`` events the session's event stream sends one new subscriber, fewer if no more come in time."""
    sent = []
    try:
        with httpx.stream("GET", f"{url}/v1/sessions/{session_id}/events",
                          timeout=httpx.Timeout(10, read=FRAME_WAIT_S)) as reply:
            opened.set()
            for line in reply.iter_lines():
                if line.startswith("data:"):
                    sent.append(json.loads(line.removeprefix("data:")))
                if len(sent) == count:
                    break
    except httpx.ReadTimeout:
        pass
    return sent


def _subscribed(url, session_id, count):
    """A subscriber of the session's event stream on its own thread, once its stream is open, and its events."""
    sent, opened = [], threading.Event()
    reader = threading.Thread(target=lambda: sent.extend(events(url, session_id, count, opened)), daemon=True)
    reader.start()
    assert opened.wait(10), "the event stream did not open"
    return reader, sent


def test_two_subscribers_and_a_step_read_the_phone_one_at_a_time(monkeypatch):
    """The element source keeps the tree of its last read, so a stream's read and a step's must not overlap."""
    phone = AppiumServer({"current_package": "com.example.app"})
    monkeypatch.setattr(appium_webdriver, "Remote", phone.remote)
    reads = PageReads()
    with serving(expose_api.app) as url:
        session_id = _start(url, PHONE)
        phone.answers["page_source"] = reads
        try:
            frames = []
            subscribers = [threading.Thread(target=lambda: frames.append(first_frame(url, session_id)), daemon=True)
                           for _ in range(2)]
            subscribers[0].start()
            assert reads.first.wait(10), "the first subscriber did not read the phone"
            # While the first subscriber's read is on the phone, a second subscriber and a step want to read it too.
            subscribers[1].start()
            step = _step(url, session_id, "Capture Pagesource")
            for subscriber in subscribers:
                subscriber.join(FRAME_WAIT_S + HOLD_S + 10)
        finally:
            httpx.delete(f"{url}/v1/sessions/{session_id}/stop", timeout=60)

    assert step.status_code == 200, step.text
    assert reads.most == 1
    assert "Pay" in step.json()["data"]["page_source"]
    assert [frame is not None and "Pay" in json.dumps(frame["elements"]) for frame in frames] == [True, True]


def test_every_events_subscriber_gets_every_event(monkeypatch):
    """A second tab sees each step too, and events no tab was there for still wait for the next one."""
    phone = AppiumServer({"current_package": "com.example.app", "page_source": PAGE})
    monkeypatch.setattr(appium_webdriver, "Remote", phone.remote)
    with serving(expose_api.app) as url:
        session_id = _start(url, PHONE)
        try:
            # The start's Launch App ran before anyone subscribed: the first subscriber gets its two events.
            first_reader, first = _subscribed(url, session_id, 4)
            second_reader, second = _subscribed(url, session_id, 2)
            step = _step(url, session_id, "Capture Pagesource")
            for reader in (first_reader, second_reader):
                reader.join(FRAME_WAIT_S + 10)
            unseen = _step(url, session_id, "Capture Pagesource")
            later = events(url, session_id, 2, threading.Event())
        finally:
            httpx.delete(f"{url}/v1/sessions/{session_id}/stop", timeout=60)

    def of(sent):
        return [(event["execution_id"], event["status"]) for event in sent]

    ran, waited = step.json()["execution_id"], unseen.json()["execution_id"]
    assert (of(first)[2:], of(second)) == ([(ran, "RUNNING"), (ran, "SUCCESS")],) * 2
    assert [status for _, status in of(first)[:2]] == ["RUNNING", "SUCCESS"]
    assert of(later) == [(waited, "RUNNING"), (waited, "SUCCESS")]
