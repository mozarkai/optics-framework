import asyncio

import pytest

from optics_framework.common.network_capture import BODY_LIMIT, EVENT, NetworkCapture, RawResponse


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


URL = "https://x/api/profile"
PROFILE = b'{"name": "ravi"}'
REVALIDATED = {"etag": '"v1"', "cache-control": "no-cache", "content-length": "0"}
UNSIZED = {"etag": '"v1"', "cache-control": "no-cache"}
NOT_READ = AssertionError("a body over the limit is read")


@pytest.mark.parametrize(("status", "headers", "body", "expected"), [
    (200, REVALIDATED, PROFILE, (200, {"name": "ravi"})),
    (304, {**REVALIDATED, "content-type": "application/json"}, PROFILE, (200, {"name": "ravi"})),
    (304, {**REVALIDATED, "etag": '"v2"'}, b"", (304, None)),
    (204, REVALIDATED, b"", (204, None)),
    (200, {"content-length": "0"}, b"", (200, None)),
    (200, {**REVALIDATED, "content-length": "10"}, b"plain text", (200, "plain text")),
    (200, UNSIZED, PROFILE, (200, {"name": "ravi"})),
    (200, UNSIZED, b"plain text", (200, "plain text")),
    (200, {**UNSIZED, "content-length": str(BODY_LIMIT + 1)}, NOT_READ, (200, None)),
], ids=["Chromium: a 200 with the 304's headers", "Selenium: the 304, with the kept body",
        "a 304 for a response that was not kept", "a 204 with the kept ETag, which is not a revalidation",
        "an empty 200 that names no version, which is not a revalidation",
        "a 200 with a body and no type, which is not a revalidation",
        "Chromium: a 200 with the headers of a 304 that has no length, and the kept body",
        "a chunked 200 with no type and a body of its own, which is not a revalidation",
        "a 200 with no type and a declared length over the limit, whose body is not read"])
async def test_a_revalidated_response_is_what_the_page_got(status, headers, body, expected):
    # Firefox's form, a 304 with no body, is checked against a real browser in the Playwright journey.
    capture = NetworkCapture()
    capture.open_scope("page")
    for raw in (RawResponse(URL, "GET", 200, {"content-type": "application/json", "etag": '"v1"'}, _body(PROFILE)),
                RawResponse(URL, "GET", status, headers, _body(body))):
        capture.action_started()
        start = capture.request_started("page")
        await capture.request_finished(start, _describe(raw))
        response = await capture.wait("page", "/api/profile", None, None, 1)
    assert (response["status"], response["body"]) == expected



def _body(data):
    async def read():
        if isinstance(data, BaseException):
            raise data
        return data
    return read


def _describe(raw):
    async def describe():
        return raw
    return describe
