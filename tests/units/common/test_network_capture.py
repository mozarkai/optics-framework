import asyncio

import pytest

from optics_framework.common.error import OpticsError
from optics_framework.common.network_capture import EVENT, NetworkCapture, RawResponse


async def test_an_event_does_not_wait_behind_a_slow_body_read():
    capture = NetworkCapture()
    capture.open_scope("page")
    capture.record_events()
    capture.action_started()
    start = capture.request_started("page")
    # The body read lasts until the wait is over, so an event that queues behind it misses the wait.
    wait_over = asyncio.Event()

    async def slow_body():
        await wait_over.wait()
        return b"{}"

    async def describe():
        return RawResponse("https://x/api/big", "GET", 200, {"content-type": "application/json"}, slow_body)

    finishing = asyncio.create_task(capture.request_finished(start, describe))
    await asyncio.sleep(0)
    capture.event_received("page", "https://x/api/events", "message", '{"n":1}', "1")
    try:
        claimed = await capture.wait("page", "/api/events", EVENT, None, 2)
    finally:
        wait_over.set()
        await finishing

    assert (claimed["event"], claimed["data"]) == ("message", {"n": 1})


@pytest.mark.parametrize(("content_type", "claimed"), [
    ("application/json", True), ("text/event-stream", False), ("Text/Event-Stream; charset=utf-8", False),
])
def test_an_answer_the_page_left_on_is_claimed_unless_it_is_a_stream(content_type, claimed):
    capture = NetworkCapture()
    capture.open_scope("page")
    capture.record_response(
        capture.request_started("page"), RawResponse("https://x/api/login", "GET", 200, {"content-type": content_type}, None),
    )

    if claimed:
        assert capture.wait_sync("page", "/api/login", None, None, 0)["reason"] == "unavailable"
    else:
        with pytest.raises(OpticsError, match="other responses: none"):
            capture.wait_sync("page", "/api/login", None, None, 0)
