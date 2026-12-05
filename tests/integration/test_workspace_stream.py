"""optics serve's workspace stream, read over real HTTP as a browser page reads it."""

import contextlib
import json
import threading
import time

import httpx
import uvicorn

FRAME_WAIT_S = 6  # a heartbeat, the only other thing a quiet stream sends, comes every 15 s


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


def screens(url, session_id, seconds):
    """The screens the session's workspace stream sends one new subscriber in its first ``seconds``."""
    sent = []
    deadline = time.monotonic() + seconds
    try:
        with httpx.stream("GET", f"{url}/v1/sessions/{session_id}/workspace/stream", params={"interval_ms": 500},
                          timeout=httpx.Timeout(10, read=seconds)) as reply:
            for line in reply.iter_lines():
                event = json.loads(line.removeprefix("data:")) if line.startswith("data:") else {}
                if "elements" in event:
                    sent.append(event)
                if time.monotonic() >= deadline:
                    break
    except httpx.ReadTimeout:
        pass
    return sent


def first_frame(url, session_id):
    """The first screen the session's workspace stream sends a new subscriber, or None if none comes in time."""
    sent = screens(url, session_id, FRAME_WAIT_S)
    return sent[0] if sent else None
