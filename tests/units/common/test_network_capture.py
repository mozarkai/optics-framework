import asyncio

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
    arriving = asyncio.create_task(capture.event_received("page", "https://x/api/events", "message", '{"n":1}', "1"))
    try:
        claimed = await capture.wait("page", "/api/events", EVENT, None, 2)
    finally:
        wait_over.set()
        await asyncio.gather(finishing, arriving)

    assert (claimed["event"], claimed["data"]) == ("message", {"n": 1})
