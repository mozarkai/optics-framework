"""Unit tests for public network response keywords, assertions, storage, and SDK integration."""

import asyncio
import json

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.api.keywords import build_keywords  # noqa: E402
from optics_framework.common.agent_core import runs_on  # noqa: E402
from optics_framework.common.config_handler import Config  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
from optics_framework.common.models import ElementData  # noqa: E402
from optics_framework.common.session_manager import SessionManager  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.units.engines.drivers.test_playwright_network_capture import FakePage, FakeResponse  # noqa: E402
from tests.units.fakes import Phone, PhoneDriver, phone_keywords  # noqa: E402


def _playwright_session(monkeypatch):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)

    manager = SessionManager()
    session_id = manager.create_session(Config(), None, None, ElementData(), None)
    session = manager.get_session(session_id)
    wrapped = InstanceFallback([driver])
    monkeypatch.setattr(session.optics, "get_driver", lambda: wrapped)
    monkeypatch.setattr(session.optics, "get_element_source", lambda: InstanceFallback([]))
    monkeypatch.setattr(session.optics, "get_image_detection", lambda: None)
    monkeypatch.setattr(session.optics, "get_text_detection", lambda: None)
    monkeypatch.setattr(session.optics, "get_llm", lambda: None)
    keywords = build_keywords(session, device=True)
    return session, page, driver, keywords, lambda: manager.terminate_session(session_id)


def test_keyword_registration_and_driver_support(monkeypatch):
    _session, _page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        for name in ("wait_for_network_response", "clear_network_responses", "assert_network_response"):
            assert name in keywords.keyword_map
            assert runs_on(keywords.keyword_map[name], driver.supports) is True
        phone_driver = PhoneDriver(Phone([]))
        for name in ("wait_for_network_response", "clear_network_responses", "assert_network_response"):
            assert runs_on(keywords.keyword_map[name], phone_driver.supports) is False
    finally:
        cleanup()


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        pytest.param({"url_pattern": ""}, Code.E0403, id="empty-url-pattern"),
        pytest.param({"url_pattern": "regex:[bad"}, Code.E0403, id="invalid-regex"),
        pytest.param({"url_pattern": "/api", "timeout": "0"}, Code.E0403, id="non-positive-timeout"),
        pytest.param({"url_pattern": "/api", "timeout": "abc"}, Code.E0403, id="non-numeric-timeout"),
        pytest.param({"url_pattern": "/api", "expected_status": "xyz"}, Code.E0403, id="invalid-status"),
        pytest.param({"url_pattern": "/api", "since": "nope"}, Code.E0403, id="invalid-since"),
    ],
)
def test_wait_parameter_validation_errors(monkeypatch, kwargs, expected_code):
    _session, _page, _driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.wait_for_network_response(**kwargs)
        assert caught.value.code == expected_code
    finally:
        cleanup()


def test_wait_default_and_custom_timeout_and_terminated_session(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        with pytest.raises(OpticsError) as timed_out:
            keywords.action_keyword.wait_for_network_response("/api/missing", timeout="0.02")
        assert timed_out.value.code == Code.E0401

        driver.run(driver._cleanup_resources())
        with pytest.raises(OpticsError) as dead:
            keywords.action_keyword.wait_for_network_response("/api/missing")
        assert dead.value.code == Code.E0102
    finally:
        cleanup()


def test_terminated_session_during_active_wait_surfaces_e0106(monkeypatch):
    _session, _page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        async def flow():
            waiter = asyncio.create_task(
                driver._wait_for_network_response_async("/api/never", lambda u: "/api/never" in u, 5.0, None, None, None)
            )
            await asyncio.sleep(0)
            await driver._cleanup_resources()
            return await waiter

        with pytest.raises(OpticsError) as caught:
            driver.run(flow())
        assert caught.value.code == Code.E0106
    finally:
        cleanup()


def test_unsupported_driver_raises_e0105(tmp_path):
    keywords = phone_keywords(Phone([]), tmp_path)
    with pytest.raises(OpticsError) as caught_wait:
        keywords.action_keyword.wait_for_network_response("/api/orders", timeout="1")
    assert caught_wait.value.code == Code.E0105

    with pytest.raises(OpticsError) as caught_clear:
        keywords.action_keyword.clear_network_responses()
    assert caught_clear.value.code == Code.E0105

    with pytest.raises(OpticsError) as caught_assert:
        keywords.verifier.assert_network_response("/api/orders", timeout="1")
    assert caught_assert.value.code == Code.E0105


def test_assert_network_response_passing_cases_and_literal_dollar(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(
            page.emit_async(
                "response",
                FakeResponse(
                    "https://shop.test/api/orders",
                    status=201,
                    method="POST",
                    body='{"data": {"id": "ord-42", "price": "$100"}, "items": [1, 2, 3]}',
                ),
            )
        )
        res = keywords.verifier.assert_network_response(
            url_pattern="/api/orders",
            expected_status="201",
            contains_text='"ord-42"',
            jsonpath="$.data.price",
            expected_value="$100",
            method="post",
            timeout="1",
        )
        assert res["status"] == 201
        assert res["body"]["data"]["id"] == "ord-42"

        driver.run(
            page.emit_async(
                "response",
                FakeResponse("https://shop.test/api/items", status=200, body='{"items": [1, 2, 3]}'),
            )
        )
        res2 = keywords.verifier.assert_network_response(
            url_pattern="/api/items",
            expected_status="200",
            jsonpath="items",
            condition="len($) == 3",
            timeout="1",
        )
        assert res2["body"]["items"] == [1, 2, 3]
    finally:
        cleanup()


@pytest.mark.parametrize(
    ("status", "body", "headers", "error", "kwargs", "expected_code"),
    [
        pytest.param(200, '{"ok": true}', None, None, {"expected_status": "201", "timeout": "0.02"}, Code.E0401, id="status-mismatch"),
        pytest.param(200, '{"ok": true}', None, None, {"contains_text": "missing"}, Code.E0401, id="text-mismatch"),
        pytest.param(200, '{"ok": true}', None, None, {"jsonpath": "$.missing"}, Code.E0401, id="jsonpath-missing"),
        pytest.param(200, '{"ok": true}', None, None, {"jsonpath": "$.ok", "expected_value": "False"}, Code.E0401, id="value-mismatch"),
        pytest.param(200, '{"items": [1]}', None, None, {"jsonpath": "$.items", "condition": "len($) > 2"}, Code.E0401, id="condition-false"),
        pytest.param(200, '{"ok": true}', None, None, {"jsonpath": "$[[invalid"}, Code.E0403, id="invalid-jsonpath"),
        pytest.param(200, "not-json", None, None, {"jsonpath": "$.ok"}, Code.E0403, id="invalid-json"),
        pytest.param(200, "", None, None, {"contains_text": "ok"}, Code.E0401, id="empty-200-body-text-miss"),
        pytest.param(204, "", None, None, {"jsonpath": "$.ok"}, Code.E0401, id="empty-204-no-body"),
        pytest.param(200, "", None, playwright_api.Error("Body evicted"), {"contains_text": "ok"}, Code.E0401, id="unreadable-body-text"),
        pytest.param(200, "", None, playwright_api.Error("Body evicted"), {"jsonpath": "$.ok"}, Code.E0401, id="unreadable-body-jsonpath"),
        pytest.param(
            200,
            b"x" * (Playwright.MAX_NETWORK_BODY_BYTES + 10),
            {"content-type": "application/json"},
            None,
            {"jsonpath": "$.ok"},
            Code.E0401,
            id="truncated-body-jsonpath",
        ),
    ],
)
def test_assert_network_response_failure_cases(monkeypatch, status, body, headers, error, kwargs, expected_code):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(
            page.emit_async(
                "response",
                FakeResponse("https://shop.test/api/check", status=status, body=body, headers=headers, error=error),
            )
        )
        with pytest.raises(OpticsError) as caught:
            keywords.verifier.assert_network_response(url_pattern="/api/check", **{"timeout": "1", **kwargs})
        assert caught.value.code == expected_code
    finally:
        cleanup()


def test_clear_network_responses_removes_buffered_and_wakes_waiters(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/old", body='{"old": true}')))
        keywords.action_keyword.clear_network_responses()
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.wait_for_network_response("/api/old", timeout="0.02")
        assert caught.value.code == Code.E0401

        async def flow():
            waiter = asyncio.create_task(
                driver._wait_for_network_response_async("/api/new", lambda u: "/api/new" in u, 1.0, None, None, None)
            )
            await asyncio.sleep(0)
            await driver._clear_network_responses_async()
            await page.emit_async("response", FakeResponse("https://shop.test/api/new", body='{"new": true}'))
            return await waiter

        res = driver.run(flow())
        assert res.body == '{"new": true}'
    finally:
        cleanup()


def test_store_as_and_subsequent_steps_via_run_project(tmp_path, monkeypatch):
    driver = Playwright({})
    page = FakePage()
    driver.page = page
    driver._watch(page)
    driver.run(
        page.emit_async(
            "response",
            FakeResponse(
                "https://shop.test/api/orders",
                status=201,
                method="POST",
                body='{"data": {"id": "ord-42", "price": "$100"}}',
                headers={"content-type": "application/json"},
            ),
        )
    )

    from optics_framework.common.factories import DeviceFactory

    monkeypatch.setattr(DeviceFactory, "get_driver", lambda *_args, **_kwargs: InstanceFallback([driver]))

    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - playwright:\n      enabled: true\nelements_sources: []\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "tc.csv").write_text("test_case,test_step\nNetwork Flow,Verify Order\n", encoding="utf-8")
    (tmp_path / "modules" / "mod.csv").write_text(
        "\n".join(
            [
                "module_name,module_step,param_1,param_2,param_3,param_4",
                "Verify Order,Wait For Network Response,/api/orders,timeout=1,store_as=order_resp,",
                "Verify Order,Assert Network Response,response=${order_resp},expected_status=201,jsonpath=$.data.price,expected_value=$100",
                "Verify Order,Assert Network Response,response=${order_resp},jsonpath=$.data.id,expected_value=ord-42,",
                "Verify Order,Assert Network Response,response=${order_resp},jsonpath=$.status,expected_value=201,",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    passed = run_project(str(tmp_path), use_printer=False)
    assert passed is True


def test_optics_sdk_facade_exposes_network_methods(monkeypatch):
    session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        optics = Optics()
        optics.session = session
        optics.session_id = session.session_id
        optics.action_keyword = keywords.action_keyword
        optics.verifier = keywords.verifier

        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/sdk", status=200, body='{"ok": "yes"}')))
        res = optics.wait_for_network_response("/api/sdk", timeout="1", store_as="sdk_resp")
        assert res["status"] == 200
        stored = json.loads(session.elements.get_first("sdk_resp"))
        assert stored["body"]["ok"] == "yes"

        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/sdk2", status=200, body='{"ok": "two"}')))
        checked = optics.assert_network_response(url_pattern="/api/sdk2", expected_status="200", jsonpath="$.ok", expected_value="two", timeout="1")
        assert checked["body"]["ok"] == "two"

        optics.clear_network_responses()
        with pytest.raises(OpticsError) as caught:
            optics.wait_for_network_response("/api/sdk2", timeout="0.02")
        assert caught.value.code == Code.E0401
    finally:
        cleanup()
