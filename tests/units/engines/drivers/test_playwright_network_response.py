"""The Playwright driver's watch of a page's own network responses."""
import asyncio

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import (  # noqa: E402
    _RESPONSE_BUFFER_SIZE,
    Playwright,
)


class FakeRequest:
    def __init__(self, method="GET"):
        self.method = method


class FakeResponse:
    """A network response as the driver keeps it: url, status, headers and a body that may be gone."""

    def __init__(self, url, status=200, method="GET", body=b'{"ok": true}', headers=None, body_error=None):
        self.url = url
        self.status = status
        self.request = FakeRequest(method)
        self.headers = headers if headers is not None else {"content-type": "application/json"}
        self._body = body
        self._body_error = body_error

    async def body(self):
        if self._body_error is not None:
            raise self._body_error
        return self._body


def await_result(driver, url_pattern, timeout_s):
    return asyncio.run(driver._wait_for_network_response_async(url_pattern, timeout_s))


def test_a_seen_response_is_returned():
    driver = Playwright({})
    driver._on_response(FakeResponse("https://app.test/api/user", status=201, method="POST"))
    found = await_result(driver, r"/api/user$", 1.0)
    assert found["url"] == "https://app.test/api/user"
    assert found["method"] == "POST"
    assert found["status_code"] == 201
    assert found["headers"] == {"content-type": "application/json"}
    assert found["body"] == {"ok": True}


def test_the_most_recent_matching_response_wins():
    driver = Playwright({})
    driver._on_response(FakeResponse("https://app.test/api/items", body=b'{"n": 1}'))
    driver._on_response(FakeResponse("https://app.test/api/items", body=b'{"n": 2}'))
    found = await_result(driver, "api/items", 1.0)
    assert found["body"] == {"n": 2}


def test_a_response_arriving_during_the_wait_is_returned():
    driver = Playwright({})

    async def arrive_later():
        await asyncio.sleep(0.3)
        driver._on_response(FakeResponse("https://app.test/api/late"))

    async def wait():
        task = asyncio.ensure_future(arrive_later())
        found = await driver._wait_for_network_response_async("api/late", 2.0)
        await task
        return found

    assert asyncio.run(wait())["url"] == "https://app.test/api/late"


def test_a_wait_that_times_out_fails_naming_the_urls_seen():
    driver = Playwright({})
    driver._on_response(FakeResponse("https://app.test/api/other"))
    with pytest.raises(OpticsError) as raised:
        await_result(driver, "api/wanted", 0.2)
    assert raised.value.code == Code.E0401
    assert "api/wanted" in str(raised.value)
    assert "https://app.test/api/other" in str(raised.value)


def test_a_pattern_that_is_not_a_regular_expression_is_rejected():
    driver = Playwright({})
    with pytest.raises(OpticsError) as raised:
        await_result(driver, "[unclosed", 0.1)
    assert raised.value.code == Code.E0201


def test_a_body_that_cannot_be_read_comes_back_empty():
    driver = Playwright({})
    driver._on_response(FakeResponse("https://app.test/api/gone", body_error=PlaywrightError("Target closed")))
    found = await_result(driver, "api/gone", 1.0)
    assert found["body"] == ""


def test_a_non_json_body_comes_back_as_text():
    driver = Playwright({})
    driver._on_response(FakeResponse("https://app.test/page", body=b"plain text", headers={"content-type": "text/plain"}))
    found = await_result(driver, "page", 1.0)
    assert found["body"] == "plain text"


def test_the_buffer_keeps_only_the_latest_responses():
    driver = Playwright({})
    for i in range(_RESPONSE_BUFFER_SIZE + 50):
        driver._on_response(FakeResponse(f"https://app.test/r/{i}"))
    assert len(driver._responses) == _RESPONSE_BUFFER_SIZE
    assert driver._responses[0].url == "https://app.test/r/50"
