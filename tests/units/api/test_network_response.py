"""Network response interception, validation, and variable extraction on Playwright and ActionKeyword."""

from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")

from optics_framework.api.action_keyword import ActionKeyword  # noqa: E402
from optics_framework.common.config_handler import Config  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.models import ElementData  # noqa: E402
from optics_framework.common.session_manager import SessionManager  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from tests.units.fakes import Phone, PhoneDriver, phone_keywords  # noqa: E402


class FakeResponse:
    """Minimal Playwright Response stand-in."""

    def __init__(
        self,
        url: str,
        status: int = 200,
        method: str = "GET",
        body: str = "",
        headers: dict | None = None,
    ):
        self.url = url
        self.status = status
        self.request = SimpleNamespace(method=method)
        self._body = body
        self.headers = headers or {"content-type": "application/json"}

    async def text(self) -> str:
        return self._body


class FakePage:
    """Minimal Playwright Page that records listeners and lets tests emit responses."""

    def __init__(self):
        self._listeners: dict[str, list] = {}

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def emit(self, event: str, payload) -> None:
        for handler in self._listeners.get(event, []):
            handler(payload)


def _playwright_session(monkeypatch):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    manager = SessionManager()
    session_id = manager.create_session(Config(), None, None, ElementData(), None)
    session = manager.get_session(session_id)
    monkeypatch.setattr(session.optics, "get_driver", lambda: driver)
    monkeypatch.setattr(session.optics, "get_element_source", lambda: [])
    monkeypatch.setattr(session.optics, "get_image_detection", lambda: None)
    monkeypatch.setattr(session.optics, "get_text_detection", lambda: None)
    monkeypatch.setattr(session.optics, "get_llm", lambda: None)
    action = ActionKeyword(session.optics)
    return session, page, driver, action, lambda: manager.terminate_session(session_id)


def test_buffered_response_fired_before_wait_is_captured_and_stored(monkeypatch):
    session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response",
            FakeResponse(
                "https://shop.test/assets/app.js", status=200, body="console.log(1)"
            ),
        )
        page.emit(
            "response",
            FakeResponse(
                "https://shop.test/api/orders",
                status=201,
                method="POST",
                body='{"data": {"id": "ord-42", "total": 99}}',
            ),
        )

        extracted = action.wait_for_network_response(
            "/api/orders",
            method="post",
            expected_status="201",
            jsonpath="$.data.id",
            expected_value="ord-42",
            store_as="order_id",
            timeout="1",
        )
        assert extracted == "ord-42"
        assert session.elements.get_first("order_id") == "ord-42"
    finally:
        cleanup()


def test_consecutive_waits_consume_matched_responses_and_clear_resets_buffer(
    monkeypatch,
):
    _session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response", FakeResponse("https://shop.test/api/items", body='{"seq": 1}')
        )
        page.emit(
            "response", FakeResponse("https://shop.test/api/items", body='{"seq": 2}')
        )

        first = action.wait_for_network_response(
            "regex:/api/items$", jsonpath="seq", timeout="1"
        )
        second = action.wait_for_network_response(
            "regex:/api/items$", jsonpath="seq", timeout="1"
        )
        assert (first, second) == (1, 2)

        page.emit(
            "response", FakeResponse("https://shop.test/api/items", body='{"seq": 3}')
        )
        action.clear_network_responses()
        with pytest.raises(OpticsError) as caught:
            action.wait_for_network_response("/api/items", timeout="0.05")
        assert caught.value.code == Code.E0401
    finally:
        cleanup()


def test_full_response_dict_and_expression_validation(monkeypatch):
    _session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response",
            FakeResponse(
                "https://shop.test/api/profile",
                status=200,
                method="GET",
                body='{"items": [1, 2, 3]}',
            ),
        )
        full = action.wait_for_network_response(
            "/api/profile", contains_text='"items"', timeout="1"
        )
        assert full["status"] == 200
        assert full["body"] == {"items": [1, 2, 3]}

        page.emit(
            "response",
            FakeResponse("https://shop.test/api/profile", body='{"items": [1, 2, 3]}'),
        )
        items = action.wait_for_network_response(
            "/api/profile",
            jsonpath="items",
            expected_value="len($) == 3",
            timeout="1",
        )
        assert items == [1, 2, 3]
    finally:
        cleanup()


@pytest.mark.parametrize(
    ("kwargs", "body", "expected_code"),
    [
        pytest.param(
            {"expected_status": "201"}, '{"ok": true}', Code.E0401, id="status mismatch"
        ),
        pytest.param(
            {"contains_text": "missing"}, '{"ok": true}', Code.E0401, id="text mismatch"
        ),
        pytest.param(
            {"jsonpath": "$.missing"}, '{"ok": true}', Code.E0401, id="jsonpath missing"
        ),
        pytest.param(
            {"jsonpath": "$.ok", "expected_value": "False"},
            '{"ok": true}',
            Code.E0401,
            id="value mismatch",
        ),
        pytest.param({"jsonpath": "$.ok"}, "not-json", Code.E0403, id="invalid json"),
        pytest.param(
            {"expected_status": "abc"},
            '{"ok": true}',
            Code.E0403,
            id="invalid expected_status",
        ),
        pytest.param(
            {"timeout": "0"}, '{"ok": true}', Code.E0403, id="non-positive timeout"
        ),
    ],
)
def test_validation_errors(monkeypatch, kwargs, body, expected_code):
    _session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response",
            FakeResponse("https://shop.test/api/check", status=200, body=body),
        )
        with pytest.raises(OpticsError) as caught:
            action.wait_for_network_response("/api/check", **kwargs)
        assert caught.value.code == expected_code
    finally:
        cleanup()


def test_invalid_regex_raises_e0403(monkeypatch):
    _session, _page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        with pytest.raises(OpticsError) as caught:
            action.wait_for_network_response("regex:[unclosed", timeout="0.1")
        assert caught.value.code == Code.E0403
    finally:
        cleanup()


def test_unsupported_driver_raises_e0105(tmp_path):
    phone = Phone([])
    action = phone_keywords(phone, tmp_path).action_keyword
    assert PhoneDriver(phone).supports("wait_for_network_response") is False
    assert Playwright({}).supports("wait_for_network_response") is True
    with pytest.raises(OpticsError) as caught:
        action.wait_for_network_response("/api/orders", timeout="1")
    assert caught.value.code == Code.E0105


@pytest.mark.parametrize("status", [204, 304])
def test_empty_body_statuses_return_empty_string_without_reading_body(
    monkeypatch, status
):
    from playwright.async_api import Error as PlaywrightError

    class UnreadableBodyResponse(FakeResponse):
        async def text(self) -> str:
            raise PlaywrightError("No body for empty status")

    _session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response",
            UnreadableBodyResponse(
                "https://shop.test/api/ping", status=status, method="DELETE"
            ),
        )
        res = action.wait_for_network_response(
            "/api/ping", expected_status=str(status), timeout="1"
        )
        assert res["status"] == status
        assert res["body"] == ""
    finally:
        cleanup()


def test_redirect_or_navigated_body_error_falls_back_to_empty_body(monkeypatch):
    from playwright.async_api import Error as PlaywrightError

    class RedirectResponse(FakeResponse):
        async def text(self) -> str:
            raise PlaywrightError("No data found for resource with given identifier")

    _session, page, _driver, action, cleanup = _playwright_session(monkeypatch)
    try:
        page.emit(
            "response",
            RedirectResponse(
                "https://shop.test/auth/callback", status=302, method="GET"
            ),
        )
        res = action.wait_for_network_response(
            "/auth/callback", expected_status="302", timeout="1"
        )
        assert res["status"] == 302
        assert res["body"] == ""
    finally:
        cleanup()


def test_concurrent_response_arrival_during_poll_does_not_mutate_error(monkeypatch):
    _session, page, driver, action, cleanup = _playwright_session(monkeypatch)
    try:

        class MutatingUrlResponse(FakeResponse):
            @property
            def url(self) -> str:
                # Simulate a new response arriving while iterating buffered responses.
                if len(driver._responses) < 2:
                    page.emit(
                        "response",
                        FakeResponse(
                            "https://shop.test/api/target", status=200, body='{"ok": 1}'
                        ),
                    )
                return self._url

            @url.setter
            def url(self, value: str) -> None:
                self._url = value

        page.emit(
            "response",
            MutatingUrlResponse("https://shop.test/api/other", status=200, body="{}"),
        )
        res = action.wait_for_network_response("/api/target", timeout="1")
        assert res["body"] == {"ok": 1}
    finally:
        cleanup()
