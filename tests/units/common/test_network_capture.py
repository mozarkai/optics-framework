import asyncio

import pytest

from optics_framework.common.network_capture import (
    EVENT,
    NetworkCapture,
    RawResponse,
    _decode,
    check_response_body,
    prepare_response_assertion,
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
async def test_json_response_supports_jsonpath_with_or_without_bom(encoding):
    capture = NetworkCapture()
    capture.open_scope("page")
    capture.action_started()
    start = capture.request_started("page")

    async def body():
        return '{"id": 42}'.encode(encoding)

    async def describe():
        return RawResponse("https://x/api/item", "GET", 200, {"content-type": "application/json"}, body)

    await capture.request_finished(start, describe)
    response = await capture.wait("page", "/api/item", "GET", None, 2)
    path, condition = "$.id", "$ == 42"
    check_response_body(response, path, condition, prepare_response_assertion(path, condition))
    assert response["body"] == {"id": 42}


@pytest.mark.parametrize("content_type", ["text/plain", "application/json"])
def test_non_json_text_keeps_its_bom(content_type):
    text = "\ufeffnot JSON"
    assert _decode(text.encode(), content_type) == text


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
