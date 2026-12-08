"""optics serve's workspace stream, read over real HTTP as a browser page reads it."""

import contextlib
import json
import pathlib
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from optics_framework.common import expose_api

pytestmark = pytest.mark.black_box

FORM = (pathlib.Path(__file__).parent / "web_fixture" / "state.html").as_uri()
FRAME_WAIT_S = 6  # a heartbeat, the only other thing a quiet stream sends, comes every 15 s
QUIET_S = 3  # six polls of an unchanged screen


@contextlib.contextmanager
def serving(app):
    """``app`` on a free port over real HTTP, where a stream's events arrive as they are sent; TestClient only hands
    a reply over once it has ended. No lifespan, so stopping it ends none of the sessions a TestClient started."""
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


def test_every_subscriber_gets_the_screen_when_it_joins(monkeypatch, chromium):
    """A second tab and a reconnect each get the current screen at once, though the screen has not changed."""
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client, serving(expose_api.app) as url:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_page_source", "playwright_find_element", "playwright_screenshot"],
        })
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
        try:
            launched = client.post(f"/v1/sessions/{session_id}/action",
                                   json={"mode": "keyword", "keyword": "Launch App", "params": [FORM]})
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
            ticked = client.post(f"/v1/sessions/{session_id}/action",
                                 json={"mode": "keyword", "keyword": "Press Element", "params": ["css=#terms"]})
            assert ticked.status_code == 200, ticked.text
            updater.join(timeout=2 * QUIET_S + 10)
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")

    # The screen does not change, so each subscriber gets it once: at once, and not again on every poll.
    sent = {"first": first, "held": held, "beside": beside, "again": again}
    assert {name: len(frames) for name, frames in sent.items()} == dict.fromkeys(sent, 1)
    assert len({frames[0]["screenshot"] for frames in sent.values()}) == 1
    assert all("City" in json.dumps(frames[0]["elements"]) for frames in sent.values())
    assert len(updated) == 2
    assert updated[0]["screenshot"] != updated[1]["screenshot"]
