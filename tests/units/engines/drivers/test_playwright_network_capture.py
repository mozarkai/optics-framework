"""Unit tests for the Playwright network response capture foundation."""

from types import SimpleNamespace
import asyncio
import weakref

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common.driver_interface import CapturedNetworkResponse  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from tests.units.fakes import Phone, PhoneDriver  # noqa: E402

try:
    from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
except ImportError:
    SeleniumDriver = None  # type: ignore[assignment,misc]


class FakeResponse:
    """Minimal Playwright Response stand-in."""

    def __init__(
        self,
        url: str,
        status: int = 200,
        method: str = "GET",
        body: bytes | str = b"",
        headers: dict[str, str] | None = None,
        error: Exception | None = None,
    ):
        self.url = url
        self.status = status
        self.request = SimpleNamespace(method=method)
        self._raw = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = {"content-type": "application/json"} if headers is None else headers
        self._error = error

    async def body(self) -> bytes:
        if self._error is not None:
            raise self._error
        return self._raw


class FakeEmitter:
    """Minimal Playwright event emitter supporting on/remove_listener/emit."""

    def __init__(self):
        self._listeners: dict[str, list] = {}

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, []))

    async def emit_async(self, event: str, payload) -> None:
        for handler in list(self._listeners.get(event, [])):
            result = handler(payload)
            if hasattr(result, "__await__"):
                await result


class FakePage(FakeEmitter):
    """Minimal Playwright Page stand-in."""

    def is_closed(self) -> bool:
        return False


class FakeContext(FakeEmitter):
    """Minimal Playwright BrowserContext stand-in."""

    def __init__(self, pages: list[FakePage] | None = None):
        super().__init__()
        self.pages = list(pages or [])

    async def close(self) -> None:
        return None


def test_metadata_extraction_and_successful_body_retrieval():
    driver = Playwright({})
    page = FakePage()
    context = FakeContext([page])
    driver._context = context
    driver.page = page
    driver._follow_pages()

    response = FakeResponse(
        "https://shop.test/api/orders?token=secret123",
        status=201,
        method="post",
        body='{"id": "ord-1"}',
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer abc"},
    )
    ref = weakref.ref(response)
    driver.run(context.emit_async("response", response))
    del response

    captured = driver.get_network_responses()
    assert len(captured) == 1
    entry = captured[0]
    assert isinstance(entry, CapturedNetworkResponse)
    assert entry.url == "https://shop.test/api/orders?token=secret123"
    assert entry.method == "POST"
    assert entry.status == 201
    assert entry.content_type == "application/json; charset=utf-8"
    assert entry.headers["authorization"] == "Bearer abc"
    assert entry.body == '{"id": "ord-1"}'
    assert entry.body_ok is True
    assert entry.body_error is None
    assert entry.timestamp > 0
    assert ref() is None
    assert "secret123" not in repr(entry)
    assert "Bearer abc" not in repr(entry)


@pytest.mark.parametrize(
    ("status", "raw_body", "error", "expected_ok", "expected_body"),
    [
        pytest.param(200, b"", None, True, "", id="genuine-empty-200"),
        pytest.param(204, b"", playwright_api.Error("no body"), True, None, id="empty-status-204"),
        pytest.param(304, b"", playwright_api.Error("no body"), True, None, id="empty-status-304"),
        pytest.param(302, b"", playwright_api.Error("redirect"), True, None, id="redirect-302"),
        pytest.param(200, b"", playwright_api.Error("Target closed"), False, None, id="playwright-error"),
        pytest.param(200, b"", TimeoutError("body timed out"), False, None, id="timeout-error"),
        pytest.param(200, b"\xff\xfe\xfd", None, False, None, id="invalid-utf8"),
    ],
)
def test_body_retrieval_distinguishes_empty_from_failure(status, raw_body, error, expected_ok, expected_body):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://shop.test/api/check", status=status, body=raw_body, error=error),
        )
    )

    entry = driver.get_network_responses()[0]
    assert entry.body_ok is expected_ok
    assert entry.body == expected_body
    if expected_ok:
        assert entry.body_error is None
    else:
        assert entry.body_error


@pytest.mark.parametrize(
    ("headers", "body", "expected_ok", "expected_truncated", "expected_body"),
    [
        pytest.param({"content-type": "text/event-stream"}, b"data: ping\n\n", True, False, None, id="sse-skipped"),
        pytest.param({"content-type": "image/png"}, b"\x89PNG", True, False, None, id="binary-skipped"),
        pytest.param(
            {"content-type": "application/json", "content-length": str(Playwright.MAX_NETWORK_BODY_BYTES + 1)},
            b"{}",
            False,
            True,
            None,
            id="content-length-over-limit",
        ),
        pytest.param(
            {"content-type": "text/plain"},
            b"x" * (Playwright.MAX_NETWORK_BODY_BYTES + 25),
            True,
            True,
            "x" * Playwright.MAX_NETWORK_BODY_BYTES,
            id="chunked-body-truncated",
        ),
    ],
)
def test_body_size_and_content_type_safeguards(headers, body, expected_ok, expected_truncated, expected_body):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://shop.test/stream", status=200, body=body, headers=headers),
        )
    )

    entry = driver.get_network_responses()[0]
    assert entry.body_ok is expected_ok
    assert entry.body_truncated is expected_truncated
    assert entry.body == expected_body


def test_bounded_storage_and_clear():
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    async def emit_many():
        for idx in range(Playwright.MAX_NETWORK_RESPONSES + 5):
            await page.emit_async(
                "response",
                FakeResponse(f"https://shop.test/api/item/{idx}", body=f'{{"idx": {idx}}}'),
            )

    driver.run(emit_many())
    captured = driver.get_network_responses()
    assert len(captured) == Playwright.MAX_NETWORK_RESPONSES
    assert captured[0].url.endswith("/5")
    assert captured[-1].url.endswith(f"/{Playwright.MAX_NETWORK_RESPONSES + 4}")

    driver.clear_network_responses()
    assert driver.get_network_responses() == []
    assert driver._network_body_bytes == 0


def test_duplicate_listener_prevention_and_cleanup():
    driver = Playwright({})
    page = FakePage()
    context = FakeContext([page])
    driver._context = context
    driver.page = page

    driver._follow_pages()
    driver._follow_pages()
    driver._watch(page)
    assert context.listener_count("response") == 1
    assert page.listener_count("response") == 0

    driver.run(context.emit_async("response", FakeResponse("https://shop.test/api/ok", body="{}")))
    assert len(driver.get_network_responses()) == 1

    driver.terminate()
    assert context.listener_count("response") == 0
    assert driver.get_network_responses() == []


def test_captures_responses_from_opened_popup_pages():
    driver = Playwright({})
    main_page = FakePage()
    popup_page = FakePage()
    context = FakeContext([main_page])
    driver._context = context
    driver.page = main_page
    driver._follow_pages()

    async def flow():
        await context.emit_async("page", popup_page)
        await context.emit_async("response", FakeResponse("https://shop.test/api/popup", body='{"popup": true}'))

    driver.run(flow())
    assert driver.page is popup_page
    captured = driver.get_network_responses()
    assert [entry.url for entry in captured] == ["https://shop.test/api/popup"]


def test_unsupported_drivers_raise_e0105():
    phone = PhoneDriver(Phone([]))
    pw = Playwright({})

    assert pw.supports("get_network_responses") is True
    assert pw.supports("clear_network_responses") is True

    drivers: list[object] = [phone]
    if SeleniumDriver is not None:
        drivers.append(SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=SimpleNamespace()))

    for driver in drivers:
        assert driver.supports("get_network_responses") is False  # type: ignore[attr-defined]
        assert driver.supports("clear_network_responses") is False  # type: ignore[attr-defined]
        with pytest.raises(OpticsError) as caught:
            driver.get_network_responses()  # type: ignore[attr-defined]
        assert caught.value.code == Code.E0105

        with pytest.raises(OpticsError) as caught_clear:
            driver.clear_network_responses()  # type: ignore[attr-defined]
        assert caught_clear.value.code == Code.E0105


def test_concurrent_callbacks_and_clear_do_not_leak_byte_accounting():
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    gate = asyncio.Event()

    class SlowResponse(FakeResponse):
        async def body(self) -> bytes:
            await gate.wait()
            return self._raw

    async def flow():
        slow_task = asyncio.create_task(
            page.emit_async("response", SlowResponse("https://shop.test/api/slow", body="slow-body"))
        )
        await asyncio.sleep(0)
        await page.emit_async("response", FakeResponse("https://shop.test/api/fast", body="fast"))
        driver._network_responses.clear()
        driver._network_body_bytes = 0
        gate.set()
        await slow_task

    driver.run(flow())
    assert driver.get_network_responses() == []
    assert driver._network_body_bytes == 0


def test_cumulative_memory_budget_evicts_oldest_bodies(monkeypatch):
    monkeypatch.setattr(Playwright, "MAX_TOTAL_NETWORK_BODY_BYTES", 20)
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    async def flow():
        await page.emit_async("response", FakeResponse("https://shop.test/1", body="a" * 12))
        await page.emit_async("response", FakeResponse("https://shop.test/2", body="b" * 12))

    driver.run(flow())
    entries = driver.get_network_responses()
    assert len(entries) == 2
    assert entries[0].body is None
    assert entries[0].body_ok is False
    assert entries[0].body_truncated is True
    assert entries[1].body == "b" * 12
    assert entries[1].body_ok is True
    assert driver._network_body_bytes == 12


def test_body_read_timeout_records_explicit_failure(monkeypatch):
    monkeypatch.setattr(Playwright, "_NETWORK_BODY_READ_TIMEOUT_S", 0.01)
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    class HangingResponse(FakeResponse):
        async def body(self) -> bytes:
            await asyncio.Future()

    driver.run(page.emit_async("response", HangingResponse("https://shop.test/hang")))
    entry = driver.get_network_responses()[0]
    assert entry.body is None
    assert entry.body_ok is False
    assert entry.body_error is not None


@pytest.mark.parametrize(
    ("payload", "expected_ok", "expected_truncated", "expected_body"),
    [
        pytest.param(b"hello ascii", True, False, "hello ascii", id="valid-ascii"),
        pytest.param("héllo € 😀".encode("utf-8"), True, False, "héllo € 😀", id="valid-multibyte-utf8"),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1) + "é".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1),
            id="two-byte-split-at-boundary",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1) + "€".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1),
            id="three-byte-split-after-1",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 2) + "€".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 2),
            id="three-byte-split-after-2",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1) + "😀".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1),
            id="four-byte-split-after-1",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 2) + "😀".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 2),
            id="four-byte-split-after-2",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 3) + "😀".encode("utf-8"),
            True,
            True,
            "a" * (Playwright.MAX_NETWORK_BODY_BYTES - 3),
            id="four-byte-split-after-3",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1) + b"\x80" + b"z",
            False,
            True,
            None,
            id="invalid-trailing-continuation-byte",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 1) + b"\xff" + b"z",
            False,
            True,
            None,
            id="invalid-trailing-leading-byte",
        ),
        pytest.param(
            b"a" * (Playwright.MAX_NETWORK_BODY_BYTES - 2) + b"\xff" + "é".encode("utf-8"),
            False,
            True,
            None,
            id="invalid-byte-immediately-before-split",
        ),
        pytest.param(
            b"a\xff" + b"b" * Playwright.MAX_NETWORK_BODY_BYTES,
            False,
            True,
            None,
            id="invalid-early-byte-on-truncated-payload",
        ),
    ],
)
def test_utf8_truncation_validation_cases(payload, expected_ok, expected_truncated, expected_body):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://shop.test/utf8", body=payload, headers={"content-type": "text/plain"}),
        )
    )
    entry = driver.get_network_responses()[0]
    assert entry.body_ok is expected_ok
    assert entry.body_truncated is expected_truncated
    assert entry.body == expected_body
    if not expected_ok:
        assert entry.body_error is not None


def test_repeated_context_setup_and_terminate_cycles():
    driver = Playwright({})
    for _ in range(2):
        page = FakePage()
        context = FakeContext([page])
        driver._context = context
        driver.page = page
        driver._follow_pages()
        driver.run(context.emit_async("response", FakeResponse("https://shop.test/cycle", body="{}")))
        assert len(driver.get_network_responses()) == 1
        driver.terminate()
        assert context.listener_count("response") == 0
        assert driver.get_network_responses() == []


@pytest.mark.parametrize(
    ("content_type", "payload", "expected_ok", "expected_body"),
    [
        pytest.param("application/json", '{"greeting": "café"}'.encode("utf-8"), True, '{"greeting": "café"}', id="utf8-json"),
        pytest.param("text/plain; charset=iso-8859-1", "café".encode("iso-8859-1"), True, "café", id="iso-8859-1"),
        pytest.param("text/plain; charset=windows-1252", b"\x93smart\x94", True, "\u201csmart\u201d", id="windows-1252"),
        pytest.param("text/plain", b"\xff\xfe", False, None, id="invalid-utf8"),
        pytest.param("text/plain; charset=bogus-encoding", b"fallback", True, "fallback", id="unknown-charset"),
        pytest.param("image/png", b"\x89PNG\r\n\x1a\n", True, None, id="binary-image"),
        pytest.param("text/event-stream", b"data: 1\n\n", True, None, id="sse-skipped"),
    ],
)
def test_charset_aware_and_binary_body_decoding(content_type, payload, expected_ok, expected_body):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    driver.run(
        page.emit_async(
            "response",
            FakeResponse("https://shop.test/decode", status=200, body=payload, headers={"content-type": content_type}),
        )
    )
    entry = driver.get_network_responses()[0]
    assert entry.status == 200
    assert entry.url == "https://shop.test/decode"
    assert entry.body_ok is expected_ok
    assert entry.body == expected_body
    if not expected_ok:
        assert entry.body_error is not None


def test_follow_pages_noop_when_context_is_none():
    driver = Playwright({})
    driver._follow_pages()
    assert driver._network_context is None
    assert driver.get_network_responses() == []

