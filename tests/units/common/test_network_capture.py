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
    capture.event_received("page", "https://x/api/events", "message", '{"n":1}', "1")
    try:
        claimed = await capture.wait("page", "/api/events", EVENT, None, 2)
    finally:
        wait_over.set()
        await finishing

    assert (claimed["event"], claimed["data"]) == ("message", {"n": 1})


def _json_response(path: str, read_body=None) -> RawResponse:
    async def empty_object():
        return b"{}"

    return RawResponse(f"https://x/api/{path}", "GET", 200, {"content-type": "application/json"}, read_body or empty_object)


async def _finish(capture: NetworkCapture, start, response: RawResponse, described: asyncio.Event | None = None) -> None:
    async def describe():
        if described:
            described.set()
        return response

    await capture.request_finished(start, describe)


async def test_late_answers_to_an_older_action_and_another_page_do_not_push_a_call_out_of_the_list():
    capture = NetworkCapture()
    capture.open_scope("page")
    capture.open_scope("background")
    late = [capture.request_started("page") for _ in range(200)]
    capture.action_started()
    await _finish(capture, capture.request_started("page"), _json_response("orders"))
    for start in late:
        await _finish(capture, start, _json_response("late"))
    for _ in range(200):
        await _finish(capture, capture.request_started("background"), _json_response("poll"))

    assert [call["url"] for call in capture.calls("page")] == ["https://x/api/orders"]


async def test_calls_are_listed_in_order_while_a_body_is_still_being_read():
    capture = NetworkCapture()
    capture.open_scope("page")
    capture.action_started()
    body_arrived, both_described = asyncio.Event(), asyncio.Event()

    async def slow_body():
        await body_arrived.wait()
        return b"{}"

    finishing = [
        asyncio.create_task(_finish(capture, capture.request_started("page"), _json_response(path, body), described))
        for path, body, described in (("big", slow_body, None), ("small", None, both_described))
    ]
    await asyncio.wait_for(both_described.wait(), 1)
    listed = [call["url"] for call in capture.calls("page")]
    body_arrived.set()
    await asyncio.gather(*finishing)

    assert listed == ["https://x/api/big", "https://x/api/small"]
    # The wait still gets them in the order they came.
    assert [(await capture.wait("page", "/api/", None, None, 1))["url"] for _ in listed] == listed
