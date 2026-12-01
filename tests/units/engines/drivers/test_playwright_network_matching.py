"""Unit tests for the Playwright network response matching and waiting engine."""

import asyncio
from types import SimpleNamespace

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common.driver_interface import CapturedNetworkResponse  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from tests.units.engines.drivers.test_playwright_network_capture import FakePage, FakeResponse  # noqa: E402
from tests.units.fakes import Phone, PhoneDriver  # noqa: E402

try:
    from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
except ImportError:
    SeleniumDriver = None  # type: ignore[assignment,misc]


def _setup_driver():
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)
    return driver, page


@pytest.mark.parametrize(
    ("pattern", "matching_url", "non_matching_url"),
    [
        pytest.param("/api/orders", "https://shop.test/api/orders?id=1", "https://shop.test/api/users", id="substring"),
        pytest.param("exact:https://shop.test/api/orders", "https://shop.test/api/orders", "https://shop.test/api/orders?id=1", id="exact"),
        pytest.param(r"regex:/api/orders/\d+$", "https://shop.test/api/orders/42", "https://shop.test/api/orders/abc", id="regex"),
    ],
)
def test_url_matching_strategies(pattern, matching_url, non_matching_url):
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse(non_matching_url, body='{"skip": true}')))
    driver.run(page.emit_async("response", FakeResponse(matching_url, body='{"hit": true}')))

    matched = driver.wait_for_network_response(pattern, timeout_s=1.0)
    assert isinstance(matched, CapturedNetworkResponse)
    assert matched.url == matching_url
    assert matched.body == '{"hit": true}'


@pytest.mark.parametrize("bad_pattern", ["", "   ", "regex:", "regex:[unclosed"])
def test_invalid_url_pattern_raises_e0403(bad_pattern):
    driver, _page = _setup_driver()
    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response(bad_pattern, timeout_s=0.5)
    assert caught.value.code == Code.E0403


def test_method_matching_is_case_insensitive_and_optional():
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/orders", method="GET", body="get")))
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/orders", method="POST", body="post")))

    post_res = driver.wait_for_network_response("/api/orders", timeout_s=1.0, method="post")
    assert post_res.method == "POST"
    assert post_res.body == "post"

    any_res = driver.wait_for_network_response("/api/orders", timeout_s=1.0)
    assert any_res.method == "GET"


def test_status_filtered_before_consumption_and_nonmatching_preserved():
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/job", status=202, body='{"state": "pending"}')))
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/job", status=200, body='{"state": "done"}')))

    done = driver.wait_for_network_response("/api/job", timeout_s=1.0, expected_status=200)
    assert done.status == 200
    assert done.body == '{"state": "done"}'

    # The 202 response was not consumed by the 200 wait and remains available.
    pending = driver.wait_for_network_response("/api/job", timeout_s=1.0, expected_status=202)
    assert pending.status == 202


def test_oldest_eligible_response_selected_and_not_consumed_twice():
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/seq", body="1")))
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/seq", body="2")))

    first = driver.wait_for_network_response("/api/seq", timeout_s=1.0)
    second = driver.wait_for_network_response("/api/seq", timeout_s=1.0)
    assert (first.body, second.body) == ("1", "2")

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("/api/seq", timeout_s=0.02)
    assert caught.value.code == Code.E0401


def test_timeout_raises_e0401_with_redacted_recent_urls():
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/other?token=secret999", body="{}")))

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("/api/missing", timeout_s=0.02, method="POST", expected_status=201)
    assert caught.value.code == Code.E0401
    assert "secret999" not in caught.value.message
    assert "https://shop.test" in caught.value.message


def test_freshness_boundary_skips_stale_responses():
    driver, page = _setup_driver()
    driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/orders", body="stale")))
    driver._network_responses[0].timestamp = 1.0
    boundary = 2.0

    async def flow():
        await asyncio.sleep(0)
        await page.emit_async("response", FakeResponse("https://shop.test/api/orders", body="fresh"))

    async def run_both():
        emit_task = asyncio.create_task(flow())
        res = await driver._wait_for_network_response_async(
            "/api/orders", lambda u: "/api/orders" in u, 1.0, None, None, boundary
        )
        await emit_task
        return res

    fresh = driver.run(run_both())
    assert fresh.body == "fresh"
    # Stale response was skipped, not consumed.
    assert len(driver.get_network_responses()) == 1


def test_concurrent_waiters_receive_distinct_responses():
    driver, page = _setup_driver()

    async def flow():
        w1 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/item", lambda u: "/api/item" in u, 1.0, None, None, None)
        )
        w2 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/item", lambda u: "/api/item" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await page.emit_async("response", FakeResponse("https://shop.test/api/item", body="first"))
        await page.emit_async("response", FakeResponse("https://shop.test/api/item", body="second"))
        return await asyncio.gather(w1, w2)

    r1, r2 = driver.run(flow())
    assert {r1.body, r2.body} == {"first", "second"}


def test_clearing_buffer_during_active_wait_keeps_waiting_for_new_response():
    driver, page = _setup_driver()

    async def flow():
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async("/api/refresh", lambda u: "/api/refresh" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await driver._clear_network_responses_async()
        await page.emit_async("response", FakeResponse("https://shop.test/api/refresh", body="after-clear"))
        return await waiter

    res = driver.run(flow())
    assert res.body == "after-clear"


def test_unreadable_body_is_propagated_not_converted_to_empty_string():
    driver, page = _setup_driver()
    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://shop.test/api/fail", error=playwright_api.Error("Body evicted")),
        )
    )

    res = driver.wait_for_network_response("/api/fail", timeout_s=1.0)
    assert res.body is None
    assert res.body_ok is False
    assert res.body_error == "Body evicted"


def test_unsupported_drivers_and_multidriver_fallback_preserve_e0105():
    phone = PhoneDriver(Phone([]))
    uninitialized_pw = Playwright({})

    assert uninitialized_pw.supports("wait_for_network_response") is True
    assert phone.supports("wait_for_network_response") is False

    drivers: list[object] = [phone]
    if SeleniumDriver is not None:
        drivers.append(SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=SimpleNamespace()))

    for drv in drivers:
        with pytest.raises(OpticsError) as caught:
            drv.wait_for_network_response("/api/orders", timeout_s=1.0)  # type: ignore[attr-defined]
        assert caught.value.code == Code.E0105

    fallback = InstanceFallback([phone, uninitialized_pw])
    with pytest.raises(OpticsError) as caught_fb:
        fallback.wait_for_network_response("/api/orders", timeout_s=1.0)
    assert caught_fb.value.code == Code.E0105


def test_cancelled_waiter_releases_claimed_response_and_waiter_registration():
    driver, page = _setup_driver()
    gate = asyncio.Event()

    class SlowResponse(FakeResponse):
        async def body(self) -> bytes:
            await gate.wait()
            return self._raw

    async def flow():
        emit_task = asyncio.create_task(
            page.emit_async("response", SlowResponse("https://shop.test/api/cancel", body="ok"))
        )
        waiter1 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/cancel", lambda u: "/api/cancel" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        waiter1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter1
        assert driver._consumed_response_ids == set()
        assert driver._network_waiters == []

        waiter2 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/cancel", lambda u: "/api/cancel" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        gate.set()
        await emit_task
        return await waiter2

    res = driver.run(flow())
    assert res.body == "ok"
    assert driver._network_waiters == []
    assert driver._consumed_response_ids == set()


def test_browser_termination_during_active_wait_raises_e0106():
    driver, _page = _setup_driver()

    async def flow():
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async("/api/never", lambda u: "/api/never" in u, 5.0, None, None, None)
        )
        await asyncio.sleep(0)
        await driver._cleanup_resources()
        with pytest.raises(OpticsError) as caught:
            await waiter
        assert caught.value.code == Code.E0106
        assert driver._network_waiters == []

    driver.run(flow())


def test_overlapping_waiters_with_subset_criteria():
    driver, page = _setup_driver()

    async def flow():
        w_200 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/job", lambda u: "/api/job" in u, 1.0, None, 200, None)
        )
        w_any = asyncio.create_task(
            driver._wait_for_network_response_async("/api/job", lambda u: "/api/job" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await page.emit_async("response", FakeResponse("https://shop.test/api/job", status=202, body="pending"))
        await page.emit_async("response", FakeResponse("https://shop.test/api/job", status=200, body="done"))
        return await asyncio.gather(w_200, w_any)

    r_200, r_any = driver.run(flow())
    assert r_200.status == 200
    assert r_any.status == 202


def test_body_read_timeout_during_match_releases_claim_and_cleans_waiter():
    driver, page = _setup_driver()

    class HangingResponse(FakeResponse):
        async def body(self) -> bytes:
            await asyncio.Future()

    async def flow():
        emit_task = asyncio.create_task(
            page.emit_async("response", HangingResponse("https://shop.test/api/hang"))
        )
        await asyncio.sleep(0)
        with pytest.raises(OpticsError) as caught:
            await driver._wait_for_network_response_async(
                "/api/hang", lambda u: "/api/hang" in u, 0.02, None, None, None
            )
        assert caught.value.code == Code.E0401
        assert driver._consumed_response_ids == set()
        assert driver._network_waiters == []
        emit_task.cancel()
        try:
            await emit_task
        except asyncio.CancelledError:
            pass

    driver.run(flow())


def test_clear_while_multiple_waiters_are_active():
    driver, page = _setup_driver()

    async def flow():
        w1 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/a", lambda u: "/api/a" in u, 1.0, None, None, None)
        )
        w2 = asyncio.create_task(
            driver._wait_for_network_response_async("/api/b", lambda u: "/api/b" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await driver._clear_network_responses_async()
        await page.emit_async("response", FakeResponse("https://shop.test/api/a", body="A"))
        await page.emit_async("response", FakeResponse("https://shop.test/api/b", body="B"))
        return await asyncio.gather(w1, w2)

    r1, r2 = driver.run(flow())
    assert (r1.body, r2.body) == ("A", "B")


def test_buffer_eviction_during_active_wait():
    driver, page = _setup_driver()

    async def flow():
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async("/api/target", lambda u: "/api/target" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        for idx in range(Playwright.MAX_NETWORK_RESPONSES + 5):
            await page.emit_async("response", FakeResponse(f"https://shop.test/noise/{idx}", body="{}"))
        await page.emit_async("response", FakeResponse("https://shop.test/api/target", body="found"))
        return await waiter

    res = driver.run(flow())
    assert res.body == "found"


def test_claimed_response_evicted_during_pending_body_read_still_receives_body():
    driver, page = _setup_driver()
    gate = asyncio.Event()

    class SlowResponse(FakeResponse):
        async def body(self) -> bytes:
            await gate.wait()
            return self._raw

    async def flow():
        slow_task = asyncio.create_task(
            page.emit_async("response", SlowResponse("https://shop.test/api/claimed", body="claimed-payload"))
        )
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async(
                "/api/claimed", lambda u: "/api/claimed" in u, 1.0, None, None, None
            )
        )
        await asyncio.sleep(0)
        for idx in range(Playwright.MAX_NETWORK_RESPONSES):
            await page.emit_async("response", FakeResponse(f"https://shop.test/noise/{idx}", body="x"))
        gate.set()
        await slow_task
        return await waiter

    res = driver.run(flow())
    assert res.body_ok is True
    assert res.body == "claimed-payload"
    assert driver._network_body_bytes == Playwright.MAX_NETWORK_RESPONSES


@pytest.mark.parametrize(
    "pattern",
    [
        "exact:https://user:secretpass@shop.test/api/auth?token=secret999",
        "https://user:secretpass@shop.test/api/auth?token=secret999",
        r"regex:https://user:secretpass@shop.test/api/auth\?token=secret999",
        "/api/auth?token=secret999",
    ],
)
def test_timeout_redacts_sensitive_url_pattern_and_preserves_matching(pattern):
    driver, page = _setup_driver()
    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response(pattern, timeout_s=0.02)
    assert caught.value.code == Code.E0401
    assert "secret999" not in caught.value.message
    assert "secretpass" not in caught.value.message

    # Matching behavior itself remains unchanged for the exact URL with query params.
    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://user:secretpass@shop.test/api/auth?token=secret999", body="ok"),
        )
    )
    matched = driver.wait_for_network_response(pattern, timeout_s=1.0)
    assert matched.url == "https://user:secretpass@shop.test/api/auth?token=secret999"
    assert matched.body == "ok"


def test_clear_during_pending_body_read_does_not_return_stale_response():
    driver, page = _setup_driver()
    gate = asyncio.Event()

    class SlowResponse(FakeResponse):
        async def body(self) -> bytes:
            await gate.wait()
            return self._raw

    async def flow():
        slow_task = asyncio.create_task(
            page.emit_async("response", SlowResponse("https://shop.test/api/item", body="stale"))
        )
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async("/api/item", lambda u: "/api/item" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await driver._clear_network_responses_async()
        gate.set()
        await slow_task
        await page.emit_async("response", FakeResponse("https://shop.test/api/item", body="fresh"))
        return await waiter

    res = driver.run(flow())
    assert res.body == "fresh"


def test_termination_during_pending_body_read_raises_e0106():
    driver, page = _setup_driver()
    gate = asyncio.Event()

    class SlowResponse(FakeResponse):
        async def body(self) -> bytes:
            await gate.wait()
            return self._raw

    async def flow():
        slow_task = asyncio.create_task(
            page.emit_async("response", SlowResponse("https://shop.test/api/item", body="ok"))
        )
        waiter = asyncio.create_task(
            driver._wait_for_network_response_async("/api/item", lambda u: "/api/item" in u, 1.0, None, None, None)
        )
        await asyncio.sleep(0)
        await driver._cleanup_resources()
        gate.set()
        await slow_task
        with pytest.raises(OpticsError) as caught:
            await waiter
        assert caught.value.code == Code.E0106

    driver.run(flow())


def test_redact_url_pattern_handles_secrets_and_unparsable_urls():
    from optics_framework.common import utils

    assert "secret" not in utils.redact_url_pattern("@:secret")
    assert utils.redact_url_pattern("https://[::1/bad") == "<unparsable url>"
    assert utils.redact_url_pattern("https://shop.test/api/orders") == "https://shop.test"
