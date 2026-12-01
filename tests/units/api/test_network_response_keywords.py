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

        coro = flow()
        with pytest.raises(OpticsError) as caught:
            driver.run(coro)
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
        res = optics.wait_for_network_response("/api/sdk", timeout="1")
        assert res["status"] == 200
        assert res["body"]["ok"] == "yes"

        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/sdk2", status=200, body='{"ok": "two"}')))
        checked = optics.assert_network_response(url_pattern="/api/sdk2", expected_status="200", jsonpath="$.ok", expected_value="two", timeout="1")
        assert checked["body"]["ok"] == "two"

        optics.clear_network_responses()
        with pytest.raises(OpticsError) as caught:
            optics.wait_for_network_response("/api/sdk2", timeout="0.02")
        assert caught.value.code == Code.E0401
    finally:
        cleanup()


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        pytest.param({"url_pattern": "/api", "timeout": "nan"}, Code.E0403, id="timeout-nan"),
        pytest.param({"url_pattern": "/api", "timeout": "inf"}, Code.E0403, id="timeout-inf"),
        pytest.param({"url_pattern": "/api", "timeout": "-inf"}, Code.E0403, id="timeout-neg-inf"),
        pytest.param({"url_pattern": "/api", "timeout": True}, Code.E0403, id="timeout-bool"),
        pytest.param({"url_pattern": "/api", "timeout": 10**400}, Code.E0403, id="timeout-overflow"),
        pytest.param({"url_pattern": "/api", "since": "nan"}, Code.E0403, id="since-nan"),
        pytest.param({"url_pattern": "/api", "since": "inf"}, Code.E0403, id="since-inf"),
        pytest.param({"url_pattern": "/api", "since": "-inf"}, Code.E0403, id="since-neg-inf"),
        pytest.param({"url_pattern": "/api", "since": True}, Code.E0403, id="since-bool"),
        pytest.param({"url_pattern": "/api", "since": 10**400}, Code.E0403, id="since-overflow"),
        pytest.param({"url_pattern": "/api", "expected_status": "99"}, Code.E0403, id="status-below-100"),
        pytest.param({"url_pattern": "/api", "expected_status": "600"}, Code.E0403, id="status-above-599"),
        pytest.param({"url_pattern": "/api", "expected_status": "-200"}, Code.E0403, id="status-negative"),
        pytest.param({"url_pattern": "/api", "expected_status": "200.5"}, Code.E0403, id="status-float-str"),
        pytest.param({"url_pattern": "/api", "expected_status": 200.5}, Code.E0403, id="status-float"),
        pytest.param({"url_pattern": "/api", "expected_status": float("inf")}, Code.E0403, id="status-inf"),
        pytest.param({"url_pattern": "/api", "expected_status": float("-inf")}, Code.E0403, id="status-neg-inf"),
        pytest.param({"url_pattern": "/api", "expected_status": float("nan")}, Code.E0403, id="status-nan"),
        pytest.param({"url_pattern": "/api", "expected_status": True}, Code.E0403, id="status-bool"),
    ],
)
def test_numeric_parameter_boundaries_raise_e0403(monkeypatch, kwargs, expected_code):
    _session, _page, _driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.wait_for_network_response(**kwargs)
        assert caught.value.code == expected_code
    finally:
        cleanup()


@pytest.mark.parametrize("status_val", ["100", "200", 200, 200.0, "599"])
def test_valid_http_status_boundaries_accepted(monkeypatch, status_val):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(
            page.emit_async("response", FakeResponse("https://shop.test/api/bound", status=int(status_val), body="ok"))
        )
        res = keywords.action_keyword.wait_for_network_response("/api/bound", expected_status=status_val, timeout="1")
        assert res["status"] == int(status_val)
    finally:
        cleanup()


def test_multidriver_fallback_routing_and_usability(monkeypatch):
    from optics_framework.api import _network

    class UnsupportedDriver:
        def supports(self, _cap: str) -> bool:
            return False

        def wait_for_network_response(self, **_kwargs):
            raise OpticsError(Code.E0105, message="unsupported")

    pw = Playwright({})
    page = FakePage()
    pw.page = page
    pw._watch(page)
    pw.run(page.emit_async("response", FakeResponse("https://shop.test/api/fb1", body='{"n": 1}')))
    pw.run(page.emit_async("response", FakeResponse("https://shop.test/api/fb2", body='{"n": 2}')))

    unsupported = UnsupportedDriver()
    fallback = InstanceFallback([unsupported, pw])
    # Active driver is unsupported, second driver is Playwright.
    fallback.current_instance = unsupported
    res = _network.call_network_driver(
        fallback,
        "wait_for_network_response",
        lambda: fallback.wait_for_network_response(url_pattern="/api/fb1", timeout_s=1.0),
    )
    assert res.body == '{"n": 1}'
    # Configured driver list is not mutated and Playwright remains usable.
    assert fallback.instances == [unsupported, pw]
    res2 = _network.call_network_driver(
        fallback,
        "wait_for_network_response",
        lambda: fallback.wait_for_network_response(url_pattern="/api/fb2", timeout_s=1.0),
    )
    assert res2.body == '{"n": 2}'


@pytest.mark.parametrize("failure_code", [Code.E0102, Code.E0105])
def test_multidriver_all_capable_falls_back_on_driver_unavailable(failure_code):
    from optics_framework.api import _network
    from optics_framework.common.driver_interface import CapturedNetworkResponse

    class UnavailableCapable:
        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            raise OpticsError(failure_code, message="driver unavailable")

    class WorkingCapable:
        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            return CapturedNetworkResponse(url="https://shop.test/ok", method="GET", status=200, body="ok")

    d1, d2 = UnavailableCapable(), WorkingCapable()
    fallback = InstanceFallback([d1, d2])
    fallback.current_instance = d1
    res = _network.call_network_driver(
        fallback,
        "wait_for_network_response",
        lambda: fallback.wait_for_network_response(url_pattern="/ok", timeout_s=1.0),
    )
    assert res.body == "ok"
    assert fallback.instances == [d1, d2]
    assert fallback.current_instance is d2


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(OpticsError(Code.E0401, message="timed out"), id="genuine-timeout-e0401"),
        pytest.param(AssertionError("status mismatch"), id="assertion-failure"),
    ],
)
def test_multidriver_does_not_swallow_functional_failures(exc):
    from optics_framework.api import _network

    class FailingDriver:
        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            raise exc

    class SecondDriver:
        def __init__(self):
            self.called = False

        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            self.called = True
            return None

    d1, d2 = FailingDriver(), SecondDriver()
    fallback = InstanceFallback([d1, d2])
    fallback.current_instance = d1
    with pytest.raises(type(exc)) as caught:
        _network.call_network_driver(
            fallback,
            "wait_for_network_response",
            lambda: fallback.wait_for_network_response(url_pattern="/ok", timeout_s=1.0),
        )
    assert caught.value is exc
    assert d2.called is False
    assert fallback.instances == [d1, d2]


def test_multidriver_preserves_e0105_over_subsequent_e0102():
    from optics_framework.api import _network

    class RefusesCapability:
        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            raise OpticsError(Code.E0105, message="refused")

    class UninitializedDriver:
        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            raise OpticsError(Code.E0102, message="not started")

    d1, d2 = RefusesCapability(), UninitializedDriver()
    fallback = InstanceFallback([d1, d2])
    with pytest.raises(OpticsError) as caught:
        _network.call_network_driver(
            fallback,
            "wait_for_network_response",
            lambda: fallback.wait_for_network_response(url_pattern="/ok", timeout_s=1.0),
        )
    assert caught.value.code == Code.E0105
    assert fallback.instances == [d1, d2]


def test_multidriver_prefers_current_instance_by_identity():
    from optics_framework.api import _network
    from optics_framework.common.driver_interface import CapturedNetworkResponse

    class EqualButDistinctDriver:
        def __init__(self, tag: str):
            self.tag = tag

        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualButDistinctDriver)

        def supports(self, _cap: str) -> bool:
            return True

        def wait_for_network_response(self, **_kwargs):
            return CapturedNetworkResponse(url=f"https://shop.test/{self.tag}", method="GET", status=200, body=self.tag)

    d1, d2 = EqualButDistinctDriver("first"), EqualButDistinctDriver("second")
    fallback = InstanceFallback([d1, d2])
    fallback.current_instance = d2
    res = _network.call_network_driver(
        fallback,
        "wait_for_network_response",
        lambda: fallback.wait_for_network_response(url_pattern="/", timeout_s=1.0),
    )
    assert res.body == "second"


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        pytest.param({"expected_value": "ok"}, id="expected-value-without-jsonpath"),
        pytest.param({"condition": "len($) > 0"}, id="condition-without-jsonpath"),
        pytest.param({"jsonpath": "$[[invalid"}, id="invalid-jsonpath"),
    ],
)
def test_assert_prevalidates_params_before_consuming_live_response(monkeypatch, bad_kwargs):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/preval", status=200, body='{"ok": true}')))
        with pytest.raises(OpticsError) as caught:
            keywords.verifier.assert_network_response(url_pattern="/api/preval", timeout="1", **bad_kwargs)
        assert caught.value.code == Code.E0403
        # Buffered response must remain unconsumed for a subsequent valid call.
        valid = keywords.verifier.assert_network_response(url_pattern="/api/preval", expected_status="200", timeout="1")
        assert valid["status"] == 200
    finally:
        cleanup()


def test_stored_plaintext_response_supports_envelope_jsonpath(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(
            page.emit_async(
                "response",
                FakeResponse(
                    "https://shop.test/api/health",
                    status=200,
                    method="GET",
                    body="OK",
                    headers={"content-type": "text/plain"},
                ),
            )
        )
        stored = keywords.action_keyword.wait_for_network_response("/api/health", timeout="1")
        stored_json = json.dumps(stored)

        res_status = keywords.verifier.assert_network_response(
            response=stored_json, jsonpath="$.status", expected_value="200"
        )
        assert res_status["status"] == 200

        res_url = keywords.verifier.assert_network_response(
            response=stored_json, jsonpath="$.url", expected_value="https://shop.test/api/health"
        )
        assert res_url["url"] == "https://shop.test/api/health"

        with pytest.raises(OpticsError) as caught:
            keywords.verifier.assert_network_response(response=stored_json, jsonpath="$.missing")
        assert caught.value.code == Code.E0403
    finally:
        cleanup()


def test_clear_network_responses_refuses_store_as_via_runner(tmp_path, monkeypatch):
    from optics_framework.common.factories import DeviceFactory

    driver = Playwright({})
    driver.page = FakePage()
    monkeypatch.setattr(DeviceFactory, "get_driver", lambda *_args, **_kwargs: InstanceFallback([driver]))

    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - playwright:\n      enabled: true\nelements_sources: []\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "tc.csv").write_text("test_case,test_step\nTC,Bad Clear\n", encoding="utf-8")
    (tmp_path / "modules" / "mod.csv").write_text(
        "module_name,module_step,param_1\nBad Clear,Clear Network Responses,store_as=res\n",
        encoding="utf-8",
    )

    assert run_project(str(tmp_path), use_printer=False) is False


def test_wait_for_network_response_stores_via_runner(tmp_path, monkeypatch):
    from optics_framework.common.factories import DeviceFactory

    driver = Playwright({})
    driver.page = FakePage()
    driver._watch(driver.page)
    driver.run(
        driver.page.emit_async(
            "response",
            FakeResponse("https://shop.test/api/runner-store", status=200, body='{"ok": true}'),
        )
    )
    monkeypatch.setattr(DeviceFactory, "get_driver", lambda *_args, **_kwargs: InstanceFallback([driver]))

    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - playwright:\n      enabled: true\nelements_sources: []\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "tc.csv").write_text("test_case,test_step\nTC,Store And Assert\n", encoding="utf-8")
    (tmp_path / "modules" / "mod.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3,param_4\n"
        "Store And Assert,Wait For Network Response,/api/runner-store,timeout=1,store_as=resp,\n"
        "Store And Assert,Assert Network Response,response=${resp},jsonpath=$.ok,expected_value=True,\n",
        encoding="utf-8",
    )

    assert run_project(str(tmp_path), use_printer=False) is True


def test_multidriver_no_capable_driver_raises_e0105():
    from optics_framework.api import _network

    class UnsupportedDriver:
        def supports(self, _cap: str) -> bool:
            return False

    fallback = InstanceFallback([UnsupportedDriver(), UnsupportedDriver()])
    with pytest.raises(OpticsError) as caught:
        _network.call_network_driver(
            fallback,
            "wait_for_network_response",
            lambda: fallback.wait_for_network_response(url_pattern="/ok", timeout_s=1.0),
        )
    assert caught.value.code == Code.E0105


@pytest.mark.parametrize(
    ("bad_condition", "expected_code"),
    [
        pytest.param("", Code.E0403, id="empty-condition"),
        pytest.param("   ", Code.E0403, id="whitespace-condition"),
        pytest.param("$ >", Code.E0403, id="syntax-error-condition"),
        pytest.param("unknown_fn($)", Code.E0406, id="disallowed-call-condition"),
        pytest.param("$.attr", Code.E0406, id="disallowed-attribute-condition"),
        pytest.param("foo > 1", Code.E0403, id="undefined-identifier-condition"),
        pytest.param("len == 1", Code.E0403, id="bare-function-name-condition"),
    ],
)
def test_assert_prevalidates_condition_before_driver_call(monkeypatch, bad_condition, expected_code):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/cond", status=200, body='{"items": [1, 2]}')))
        calls = 0
        orig_wait = driver.wait_for_network_response

        def spy_wait(*args, **kwargs):
            nonlocal calls
            calls += 1
            return orig_wait(*args, **kwargs)

        monkeypatch.setattr(driver, "wait_for_network_response", spy_wait)

        with pytest.raises(OpticsError) as caught:
            keywords.verifier.assert_network_response(
                url_pattern="/api/cond",
                jsonpath="$.items",
                condition=bad_condition,
                timeout="1",
            )
        assert caught.value.code == expected_code
        assert calls == 0

        # Buffered response must remain unconsumed for a subsequent valid call.
        valid = keywords.verifier.assert_network_response(
            url_pattern="/api/cond",
            jsonpath="$.items",
            condition="len($) == 2",
            timeout="1",
        )
        assert valid["status"] == 200
        assert calls == 1
    finally:
        cleanup()


def test_assert_valid_condition_regression(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(page.emit_async("response", FakeResponse("https://shop.test/api/valid-cond", status=200, body='{"count": "3", "items": [1, 2]}')))
        stored = keywords.action_keyword.wait_for_network_response("/api/valid-cond", timeout="1")
        stored_json = json.dumps(stored)

        result = keywords.verifier.assert_network_response(
            response=stored_json,
            jsonpath="$.count",
            condition="int($) >= 3 and float($) == 3.0 and str($) == '3' and bool($)",
        )
        assert result["status"] == 200

        result_len = keywords.verifier.assert_network_response(
            response=stored_json,
            jsonpath="$.items",
            condition="len($) == 2 and $[0] == 1",
        )
        assert result_len["status"] == 200
    finally:
        cleanup()


def test_sensitive_response_headers_are_redacted_in_public_dict(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        driver.run(
            page.emit_async(
                "response",
                FakeResponse(
                    "https://shop.test/api/auth",
                    status=200,
                    body='{"ok": true}',
                    headers={
                        "Content-Type": "application/json",
                        "X-Trace-Id": "trace-42",
                        "Authorization": "Bearer top-secret",
                        "Proxy-Authorization": "Basic proxy-secret",
                        "Cookie": "sid=cookie-secret",
                        "Set-Cookie": "session=setcookie-secret; HttpOnly",
                    },
                ),
            )
        )
        res = keywords.action_keyword.wait_for_network_response("/api/auth", timeout="1")
        headers = res["headers"]
        for sensitive_key in ("authorization", "proxy-authorization", "cookie", "set-cookie"):
            assert sensitive_key in headers
            assert headers[sensitive_key] == "<redacted>"

        assert headers["content-type"] == "application/json"
        assert headers["x-trace-id"] == "trace-42"

        serialized = json.dumps(res)
        for secret in ("top-secret", "proxy-secret", "cookie-secret", "setcookie-secret"):
            assert secret not in serialized

        checked = keywords.verifier.assert_network_response(
            response=serialized,
            jsonpath="$.headers.x-trace-id",
            expected_value="trace-42",
        )
        assert checked["status"] == 200
    finally:
        cleanup()


def test_stored_response_truncated_and_unavailable_body_assertions(monkeypatch):
    _session, _page, _driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        truncated_payload = json.dumps(
            {
                "url": "https://shop.test/api/big",
                "method": "GET",
                "status": 200,
                "headers": {"content-type": "application/json"},
                "content_type": "application/json",
                "body": {"foo": "partial"},
                "body_ok": True,
                "body_error": None,
                "body_truncated": True,
                "timestamp": 100.0,
            }
        )
        # Metadata-only envelope assertions succeed even when body is truncated.
        assert (
            keywords.verifier.assert_network_response(
                response=truncated_payload, jsonpath="$.status", expected_value="200"
            )["status"]
            == 200
        )

        # Body-targeting JSONPath expressions must reject truncated bodies with E0401.
        for bad_path in ("$.body", "$.body.foo", "$.foo"):
            with pytest.raises(OpticsError) as caught:
                keywords.verifier.assert_network_response(response=truncated_payload, jsonpath=bad_path)
            assert caught.value.code == Code.E0401

        unavailable_payload = json.dumps(
            {
                "url": "https://shop.test/api/evicted",
                "method": "GET",
                "status": 200,
                "headers": {"content-type": "application/json"},
                "content_type": "application/json",
                "body": None,
                "body_ok": False,
                "body_error": "Response body evicted due to memory budget",
                "body_truncated": True,
                "timestamp": 101.0,
            }
        )
        assert (
            keywords.verifier.assert_network_response(
                response=unavailable_payload, jsonpath="$.status", expected_value="200"
            )["status"]
            == 200
        )
        for bad_path in ("$.body", "$.foo"):
            with pytest.raises(OpticsError) as caught:
                keywords.verifier.assert_network_response(response=unavailable_payload, jsonpath=bad_path)
            assert caught.value.code == Code.E0401

        complete_payload = json.dumps(
            {
                "url": "https://shop.test/api/complete",
                "method": "GET",
                "status": 200,
                "headers": {"content-type": "application/json"},
                "content_type": "application/json",
                "body": {"foo": "bar"},
                "body_ok": True,
                "body_error": None,
                "body_truncated": False,
                "timestamp": 102.0,
            }
        )
        ok_res = keywords.verifier.assert_network_response(
            response=complete_payload, jsonpath="$.foo", expected_value="bar"
        )
        assert ok_res["body"]["foo"] == "bar"
    finally:
        cleanup()


def test_truncated_body_does_not_shadow_envelope_metadata_jsonpath(monkeypatch):
    _session, _page, _driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        shadowed_payload = json.dumps(
            {
                "url": "https://shop.test/api/shadow",
                "method": "GET",
                "status": 200,
                "headers": {"content-type": "application/json"},
                "content_type": "application/json",
                "body": {"status": 201},
                "body_ok": True,
                "body_error": None,
                "body_truncated": True,
                "timestamp": 103.0,
            }
        )
        with pytest.raises(OpticsError) as caught:
            keywords.verifier.assert_network_response(
                response=shadowed_payload, jsonpath="$.status", expected_value="201"
            )
        assert caught.value.code == Code.E0401

        actual = keywords.verifier.assert_network_response(
            response=shadowed_payload, jsonpath="$.status", expected_value="200"
        )
        assert actual["status"] == 200
    finally:
        cleanup()


@pytest.mark.parametrize(
    "param_name",
    [
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "authorization",
        "auth",
        "session",
        "session_id",
    ],
)
def test_redact_url_secrets_redacts_all_sensitive_params_and_credentials(param_name):
    from optics_framework.common import utils

    raw = f"https://alice:s3cr3t@shop.test:8443/api/cb?{param_name}=secret_val&page=2#frag"
    redacted = utils.redact_url_secrets(raw)
    assert redacted == f"https://shop.test:8443/api/cb?{param_name}=<redacted>&page=2#frag"
    for leak in ("alice", "s3cr3t", "secret_val"):
        assert leak not in redacted


def test_redact_url_secrets_edge_cases():
    from optics_framework.common import utils

    # Case-insensitive, duplicate, and URL-encoded parameter names/values.
    encoded = "https://shop.test/cb?ToKeN=v1&token=v2&api%5Fkey=my%20secret&tag=a&tag=b&q=ok%20go"
    assert utils.redact_url_secrets(encoded) == (
        "https://shop.test/cb?ToKeN=<redacted>&token=<redacted>&api_key=<redacted>&tag=a&tag=b&q=ok+go"
    )
    assert "my secret" not in utils.redact_url_secrets(encoded)

    # URLs without credentials or sensitive parameters remain unchanged.
    clean = "https://shop.test:8443/api/health?page=2&sort=asc#top"
    assert utils.redact_url_secrets(clean) == clean

    # Malformed URLs do not leak credentials.
    malformed = "https://alice:s3cr3t@[::1"
    redacted_malformed = utils.redact_url_secrets(malformed)
    assert redacted_malformed == "<unparsable url>"
    assert "s3cr3t" not in redacted_malformed


def test_serialized_response_redacts_url_while_matching_uses_raw_url(monkeypatch):
    _session, page, driver, keywords, cleanup = _playwright_session(monkeypatch)
    try:
        raw_url = "https://alice:s3cr3t@shop.test:8443/api/auth?Token=tok123&page=2#done"
        driver.run(page.emit_async("response", FakeResponse(raw_url, status=200, body='{"ok": true}')))
        res = keywords.action_keyword.wait_for_network_response("exact:" + raw_url, timeout="1")
        assert res["url"] == "https://shop.test:8443/api/auth?Token=<redacted>&page=2#done"
        serialized = json.dumps(res)
        for secret in ("alice", "s3cr3t", "tok123"):
            assert secret not in serialized

        # Regex and substring matching against query parameters still match internal raw URL.
        driver.run(page.emit_async("response", FakeResponse(raw_url, status=200, body='{"ok": true}')))
        regex_res = keywords.action_keyword.wait_for_network_response(r"regex:Token=tok123", timeout="1")
        assert regex_res["url"] == "https://shop.test:8443/api/auth?Token=<redacted>&page=2#done"

        driver.run(page.emit_async("response", FakeResponse(raw_url, status=200, body='{"ok": true}')))
        sub_res = keywords.action_keyword.wait_for_network_response("tok123", timeout="1")
        assert sub_res["url"] == "https://shop.test:8443/api/auth?Token=<redacted>&page=2#done"
    finally:
        cleanup()
