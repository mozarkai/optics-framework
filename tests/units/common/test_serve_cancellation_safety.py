"""Regression tests for session execution safety after HTTP request cancellation."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import copy
import gc
import json
import os
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from optics_framework.common import (
    execution as execution_module,
    expose_api,
    locator_routes,
    server_metrics,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import EventManager
from optics_framework.common.execution import KeywordExecutor
from optics_framework.common.models import DeviceValues, ElementData
from optics_framework.common.session_manager import Session, SessionConflictError, SessionManager, _end
from optics_framework.helper import mcp_server

pytestmark = pytest.mark.white_box

# 1x1 transparent PNG
_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\x0bIDATx\x9cc``\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


def _drain_events(session: Session) -> list[dict]:
    events = []
    while not session.event_queue.empty():
        events.append(session.event_queue.get_nowait())
    return events


def _register_session(monkeypatch, driverless_session) -> Session:
    manager = SessionManager()
    session = driverless_session()
    manager.sessions[session.session_id] = session
    monkeypatch.setattr(expose_api, "session_manager", manager)
    return session


def _install_fake_keywords(monkeypatch, keyword_map: dict):
    class _FakeActionKeyword:
        def _start_popup_run(self):
            return None

    fake = SimpleNamespace(action_keyword=_FakeActionKeyword(), keyword_map=keyword_map)
    monkeypatch.setattr(expose_api, "build_keywords", lambda _session, **_kwargs: fake)
    monkeypatch.setattr(execution_module, "build_keywords", lambda _session, **_kwargs: fake)


async def _wait_event(event: threading.Event, timeout: float = 2.0) -> None:
    assert await asyncio.to_thread(event.wait, timeout), "Timed out waiting for worker barrier"


def _blocking_call(result: object = "ok"):
    started = threading.Event()
    release = threading.Event()

    def fn(*_args, **_kwargs):
        started.set()
        assert release.wait(timeout=3.0)
        return result

    return started, release, fn


def _register_multi_device(monkeypatch, driverless_session):
    manager = SessionManager()
    group = driverless_session()
    dev1 = driverless_session()
    dev2 = driverless_session()
    dev1.group = group
    dev2.group = group
    dev1.device = "phone_a"
    dev2.device = "phone_b"
    group.devices = {"phone_a": dev1, "phone_b": dev2}
    manager.sessions[group.session_id] = group
    monkeypatch.setattr(expose_api, "session_manager", manager)
    return manager, group, dev1, dev2


async def _cancel_and_expect(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _start_first_and_queue_second(monkeypatch, driverless_session):
    session = _register_session(monkeypatch, driverless_session)
    first_started = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []

    def first_op():
        calls.append("first")
        first_started.set()
        assert release_first.wait(timeout=3.0)
        return "one"

    def second_op():
        calls.append("second")
        return "two"

    _install_fake_keywords(monkeypatch, {"first_op": first_op, "second_op": second_op})
    t1 = asyncio.create_task(
        expose_api.execute_keyword(
            session.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="First Op", params=[]),
        )
    )
    await _wait_event(first_started)

    t2 = asyncio.create_task(
        expose_api.execute_keyword(
            session.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="Second Op", params=[]),
        )
    )
    done, _ = await asyncio.wait({t2}, timeout=0.05)
    assert not done
    return session, release_first, calls, t1, t2


async def _run_cancelled_fallback_click(monkeypatch, driverless_session, candidates: list[str]):
    session = _register_session(monkeypatch, driverless_session)
    started = threading.Event()
    release = threading.Event()
    attempts: list[str] = []

    def click_element(element: str):
        attempts.append(element)
        if element == "first":
            started.set()
            assert release.wait(timeout=3.0)
            raise OpticsError(Code.E0201, "not found")
        return element

    _install_fake_keywords(monkeypatch, {"click_element": click_element})
    task = asyncio.create_task(
        expose_api.execute_keyword(
            session.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="Click Element", params=[candidates]),
        )
    )
    await _wait_event(started)
    await _cancel_and_expect(task)

    release.set()
    assert await session.await_inflight(2.0) is True
    return session, attempts


@contextmanager
def _capture_loop_errors():
    loop = asyncio.get_running_loop()
    loop_errors: list[dict] = []
    previous_handler = loop.get_exception_handler()

    def _capture(ev_loop, context):
        loop_errors.append(context)
        if previous_handler is not None:
            previous_handler(ev_loop, context)

    loop.set_exception_handler(_capture)
    try:
        yield loop_errors
    finally:
        loop.set_exception_handler(previous_handler)


def test_cancelled_keyword_keeps_locks_until_worker_exits_and_rejects_overlap(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def slow_op():
            calls.append("slow_op")
            started.set()
            assert release.wait(timeout=3.0)
            return "ok"

        def other_op():
            calls.append("other_op")
            return "other"

        _install_fake_keywords(monkeypatch, {"slow_op": slow_op, "other_op": other_op})

        t1 = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Slow Op", params=[]),
            )
        )
        await _wait_event(started)

        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        assert session.request_lock.locked()
        assert session.keyword_lock.locked()
        assert session.has_abandoned_work()

        other_req = expose_api.ExecuteRequest(mode="keyword", keyword="Other Op", params=[])
        with pytest.raises(HTTPException) as exc_kw:
            await expose_api.execute_keyword(session.session_id, other_req)
        assert exc_kw.value.status_code == 409

        loc_resp = await asyncio.to_thread(
            TestClient(expose_api.app).post,
            f"/v1/sessions/{session.session_id}/locators",
            json={"element": "btn"},
        )
        assert loc_resp.status_code == 409

        assert calls == ["slow_op"]

        release.set()
        assert await session.await_inflight(2.0) is True
        assert not session.request_lock.locked()
        assert not session.keyword_lock.locked()
        assert not session.has_abandoned_work()

        res = await expose_api.execute_keyword(
            session.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="Other Op", params=[]),
        )
        assert res.data == {"result": "other"}
        assert calls == ["slow_op", "other_op"]
        session.stop_worker()

    asyncio.run(run())


def test_cancelled_queued_request_does_not_execute_later(monkeypatch, driverless_session):
    async def run():
        session, release_first, calls, t1, t2 = await _start_first_and_queue_second(
            monkeypatch, driverless_session
        )

        await _cancel_and_expect(t2)

        release_first.set()
        res1 = await t1
        assert res1.data == {"result": "one"}
        assert calls == ["first"]
        events = _drain_events(session)
        assert [e["status"] for e in events] == [expose_api.STATUS_RUNNING, expose_api.STATUS_SUCCESS]
        session.stop_worker()

    asyncio.run(run())


def test_temp_template_overrides_preserved_until_cancelled_worker_finishes(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        observed_paths: list[str] = []

        def use_template():
            started.set()
            assert release.wait(timeout=3.0)
            path = session.request_template_overrides["btn"]
            assert os.path.exists(path)
            observed_paths.append(path)
            return path

        _install_fake_keywords(monkeypatch, {"use_template": use_template})

        t1 = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(
                    mode="keyword",
                    keyword="Use Template",
                    params=[],
                    template_images={"btn": _PNG_B64},
                ),
            )
        )
        await _wait_event(started)

        path_before_cancel = session.request_template_overrides.get("btn")
        assert path_before_cancel is not None
        assert os.path.exists(path_before_cancel)

        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        assert os.path.exists(path_before_cancel)
        assert session.request_template_overrides.get("btn") == path_before_cancel

        release.set()
        assert await session.await_inflight(2.0) is True
        assert observed_paths == [path_before_cancel]
        assert session.request_template_overrides == {}
        assert not os.path.exists(path_before_cancel)
        session.stop_worker()

    asyncio.run(run())


def test_appium_settings_and_workspace_data_locked_and_reject_abandoned(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        seen_threads: list[int] = []

        driver_instance = MagicMock()
        driver_instance.update_appium_settings = lambda settings: seen_threads.append(threading.get_ident())
        session.driver = SimpleNamespace(active_instance=driver_instance)

        verifier = MagicMock()
        verifier._safe_capture_screenshot_np.side_effect = lambda: None
        verifier._collect_interactive_elements.side_effect = lambda *_args: []
        session.optics = SimpleNamespace(build=lambda _cls: verifier)

        def blocking_keyword():
            started.set()
            assert release.wait(timeout=3.0)
            return "ok"

        _install_fake_keywords(monkeypatch, {"blocking_keyword": blocking_keyword})

        t1 = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Blocking Keyword", params=[]),
            )
        )
        await _wait_event(started)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        settings_update = expose_api.AppiumSettingsUpdate(settings={"autoAcceptAlerts": True})
        with pytest.raises(HTTPException) as exc_settings:
            await expose_api.update_appium_settings(session.session_id, settings_update)
        assert exc_settings.value.status_code == 409

        workspace_during_abandoned = await expose_api._gather_workspace_data(session)
        assert workspace_during_abandoned[expose_api.KEY_SCREENSHOT_FAILED] is True
        verifier._safe_capture_screenshot_np.assert_not_called()

        release.set()
        assert await session.await_inflight(2.0) is True

        main_tid = threading.get_ident()
        resp = await expose_api.update_appium_settings(
            session.session_id,
            expose_api.AppiumSettingsUpdate(settings={"autoAcceptAlerts": True}),
        )
        assert resp == {"settings": ["autoAcceptAlerts"]}
        assert seen_threads
        assert seen_threads[0] != main_tid

        workspace_after = await expose_api._gather_workspace_data(session)
        assert workspace_after["elements"] == []
        assert verifier._safe_capture_screenshot_np.call_count == 1
        session.stop_worker()

    asyncio.run(run())


def test_delete_session_waits_for_settle_or_quarantines_wedged_worker(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        close_calls: list[str] = []
        terminated_drivers: list[str] = []

        session.driver = SimpleNamespace(terminate=lambda: terminated_drivers.append("terminated"))

        def slow_op():
            started.set()
            assert release.wait(timeout=3.0)
            return "done"

        def close_app():
            close_calls.append("close")
            return None

        _install_fake_keywords(
            monkeypatch,
            {"slow_op": slow_op, "close_and_terminate_app": close_app},
        )

        t1 = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Slow Op", params=[]),
            )
        )
        await _wait_event(started)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # Wedged worker keeps delete_session bounded: quarantines without concurrent terminate or close_app.
        res = await asyncio.wait_for(expose_api.delete_session(session.session_id), timeout=1.0)
        assert res.status == "terminated"
        assert session.is_quarantined()
        assert close_calls == []
        assert terminated_drivers == []
        assert expose_api.session_manager.get_session(session.session_id) is None

        release.set()
        assert await session.await_inflight(2.0) is True
        assert await session.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        session.stop_worker()

    asyncio.run(run())


def test_delete_session_closes_and_terminates_when_settled(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "1.0")
        session = _register_session(monkeypatch, driverless_session)
        events: list[str] = []
        session.driver = SimpleNamespace(terminate=lambda: events.append("driver_terminate"))

        def close_app():
            events.append("close_app")
            return None

        _install_fake_keywords(monkeypatch, {"close_and_terminate_app": close_app})

        stop_task_a = asyncio.create_task(expose_api.delete_session(session.session_id))
        stop_task_b = asyncio.create_task(expose_api.delete_session(session.session_id))
        res_a, res_b = await asyncio.gather(stop_task_a, stop_task_b)
        assert res_a.status == "terminated"
        assert res_b.status == "terminated"
        assert events == ["close_app", "driver_terminate"]

    asyncio.run(run())


def test_lifespan_shutdown_bounded_with_wedged_worker_and_launch(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        terminated: list[str] = []
        session.driver = SimpleNamespace(terminate=lambda: terminated.append("terminated"))

        def wedged():
            started.set()
            assert release.wait(timeout=3.0)
            return "late"

        _install_fake_keywords(monkeypatch, {"wedged": wedged})
        running = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Wedged", params=[]),
            )
        )
        await _wait_event(started)

        launch_release = asyncio.Event()

        async def wedged_launch():
            await launch_release.wait()

        launch_task = asyncio.create_task(wedged_launch())
        expose_api._launches.add(launch_task)
        launch_task.add_done_callback(expose_api._on_launch_done)

        async def shutdown_app():
            async with expose_api._end_sessions_on_shutdown(expose_api.app):
                pass

        await asyncio.wait_for(shutdown_app(), timeout=1.0)
        assert session.is_quarantined()
        assert terminated == []
        assert expose_api.session_manager.get_session(session.session_id) is None

        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        release.set()
        launch_release.set()
        await asyncio.gather(launch_task, return_exceptions=True)
        assert await session.await_inflight(2.0) is True
        assert await session.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        session.stop_worker()

    asyncio.run(run())


def test_fallback_stops_before_next_attempt_on_cancellation(monkeypatch, driverless_session):
    async def run():
        session, attempts = await _run_cancelled_fallback_click(
            monkeypatch, driverless_session, ["first", "second", "third"]
        )
        assert attempts == ["first"]
        session.stop_worker()

    asyncio.run(run())


def test_terminal_events_exactly_once_and_event_generator_exits(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()

        def failing_after_cancel():
            started.set()
            assert release.wait(timeout=3.0)
            raise RuntimeError("boom after cancel")

        def passing():
            return "ok"

        _install_fake_keywords(
            monkeypatch,
            {"failing_after_cancel": failing_after_cancel, "passing": passing},
        )

        # Success case
        ok_resp = await expose_api.execute_keyword(
            session.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="Passing", params=[]),
        )
        assert [e["status"] for e in _drain_events(session)] == [expose_api.STATUS_RUNNING, expose_api.STATUS_SUCCESS]
        assert ok_resp.status == expose_api.STATUS_SUCCESS

        # Cancelled case whose worker raises later -> exactly [running, cancelled]
        t_cancel = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Failing After Cancel", params=[]),
            )
        )
        await _wait_event(started)
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        release.set()
        assert await session.await_inflight(2.0) is True

        # End session cleanly and verify event_generator drains two events and exits cleanly.
        expose_api.session_manager.sessions.pop(session.session_id, None)
        stream = expose_api.event_generator(session)
        try:
            first_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
            second_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
            assert [
                json.loads(first_chunk["data"])["status"],
                json.loads(second_chunk["data"])["status"],
            ] == [expose_api.STATUS_RUNNING, expose_api.STATUS_CANCELLED]
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), timeout=1.0)
        finally:
            await stream.aclose()
        session.stop_worker()

    asyncio.run(run())


def test_no_unretrieved_task_exception_on_abandoned_failure(monkeypatch, driverless_session):
    async def run():
        with _capture_loop_errors() as loop_errors:
            session = _register_session(monkeypatch, driverless_session)
            started = threading.Event()
            release = threading.Event()

            def late_boom():
                started.set()
                assert release.wait(timeout=3.0)
                raise RuntimeError("late worker failure")

            _install_fake_keywords(monkeypatch, {"late_boom": late_boom})

            task = asyncio.create_task(
                expose_api.execute_keyword(
                    session.session_id,
                    expose_api.ExecuteRequest(mode="keyword", keyword="Late Boom", params=[]),
                )
            )
            await _wait_event(started)
            await _cancel_and_expect(task)

            release.set()
            assert await session.await_inflight(2.0) is True
            gc.collect()
            await asyncio.sleep(0)
            assert loop_errors == []
            session.stop_worker()

    asyncio.run(run())


def test_multi_device_partial_stop_and_device_values_thread_safety(monkeypatch, driverless_session):
    async def run():
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)
        shared_elements = ElementData()
        group.elements = shared_elements
        dev1.elements = shared_elements
        dev2.elements = shared_elements

        closed: list[str] = []
        dev1.driver = SimpleNamespace(terminate=lambda: closed.append("dev1_driver"))
        dev2.driver = SimpleNamespace(terminate=lambda: closed.append("dev2_driver"))

        _install_fake_keywords(
            monkeypatch,
            {
                "close_and_terminate_app": lambda: closed.append("close_app"),
                "ping": lambda: "pong",
            },
        )

        # Thread-safety stress on shared DeviceValues across concurrent workers
        values = DeviceValues({"device_id": "1"}, {"device_id": "phone_a"}, shared_elements.elements, shared_elements.lock)
        errors: list[Exception] = []
        start_barrier = threading.Barrier(4)

        def _worker(idx: int):
            try:
                start_barrier.wait(timeout=2.0)
                for n in range(50):
                    key = f"k_{idx}_{n % 5}"
                    shared_elements.store(key, f"val_{idx}_{n}")
                    values[f"direct_{idx}"] = [str(n)]
                    _ = dict(values.items())
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
            assert not thread.is_alive()
        assert errors == []

        # Stop only dev1: dev2 keeps running independently.
        res1 = await expose_api.delete_session(dev1.session_id)
        assert res1.status == "terminated"
        assert manager.get_session(dev1.session_id) is None
        assert manager.get_session(dev2.session_id) is dev2
        assert manager.get_session(group.session_id) is group

        ping_res = await expose_api.execute_keyword(
            dev2.session_id,
            expose_api.ExecuteRequest(mode="keyword", keyword="Ping", params=[]),
        )
        assert ping_res.data == {"result": "pong"}

        # Stopping the last remaining device ends the whole group.
        res2 = await expose_api.delete_session(dev2.session_id)
        assert res2.status == "terminated"
        assert manager.get_session(group.session_id) is None
        assert closed == ["close_app", "dev1_driver", "close_app", "dev2_driver"]

    asyncio.run(run())


def test_execution_engine_propagates_session_conflict_on_cancelled_worker(driverless_session):
    async def run():
        manager = SessionManager()
        session = driverless_session()
        manager.sessions[session.session_id] = session
        started = threading.Event()
        release = threading.Event()

        def slow_kw():
            started.set()
            assert release.wait(timeout=3.0)
            return "ok"

        runner = SimpleNamespace(keyword_map={"slow_kw": slow_kw})
        executor = KeywordExecutor("slow_kw", [], EventManager())
        task = asyncio.create_task(executor.execute(session, runner))
        await _wait_event(started)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        conflicting_executor = KeywordExecutor("slow_kw", [], EventManager())
        with pytest.raises(SessionConflictError):
            await conflicting_executor.execute(session, runner)

        release.set()
        assert await session.await_inflight(2.0) is True
        assert await session.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        session.stop_worker()

    asyncio.run(run())


def test_locator_check_cancellation_retains_keyword_lock_and_rejects_overlap(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def slow_check(_session, _body, _sharing):
            calls.append("slow_check")
            started.set()
            assert release.wait(timeout=3.0)
            return {"results": []}

        monkeypatch.setattr(locator_routes, "check", slow_check)
        body = locator_routes.LocatorCheck(element="btn")

        task = asyncio.create_task(locator_routes.check_locked(session, body, [session]))
        await _wait_event(started)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert session.keyword_lock.locked()
        assert session.has_abandoned_work()

        with pytest.raises(SessionConflictError):
            await locator_routes.check_locked(session, body, [session])

        release.set()
        assert await session.await_inflight(2.0) is True
        assert not session.keyword_lock.locked()
        assert not session.has_abandoned_work()

        assert await locator_routes.check_locked(session, body, [session]) == {"results": []}
        assert calls == ["slow_check", "slow_check"]
        session.stop_worker()

    asyncio.run(run())


def test_update_appium_settings_and_workspace_data_cancellation_safety(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started_settings = threading.Event()
        release_settings = threading.Event()

        def slow_update(_settings):
            started_settings.set()
            assert release_settings.wait(timeout=3.0)

        driver_instance = MagicMock()
        driver_instance.update_appium_settings = slow_update
        session.driver = SimpleNamespace(active_instance=driver_instance)

        settings_task = asyncio.create_task(
            expose_api.update_appium_settings(
                session.session_id,
                expose_api.AppiumSettingsUpdate(settings={"autoAcceptAlerts": True}),
            )
        )
        await _wait_event(started_settings)
        settings_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await settings_task

        assert session.keyword_lock.locked()
        settings_req = expose_api.AppiumSettingsUpdate(settings={"autoAcceptAlerts": False})
        with pytest.raises(HTTPException) as exc:
            await expose_api.update_appium_settings(session.session_id, settings_req)
        assert exc.value.status_code == 409

        release_settings.set()
        assert await session.await_inflight(2.0) is True
        assert not session.keyword_lock.locked()

        started_ws, release_ws, slow_screenshot = _blocking_call(None)
        verifier = MagicMock()
        verifier._safe_capture_screenshot_np.side_effect = slow_screenshot
        verifier._collect_interactive_elements.side_effect = lambda *_args: []
        session.optics = SimpleNamespace(build=lambda _cls: verifier)

        ws_task = asyncio.create_task(expose_api._gather_workspace_data(session))
        await _wait_event(started_ws)
        ws_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ws_task

        assert session.keyword_lock.locked()
        release_ws.set()
        assert await session.await_inflight(2.0) is True
        assert not session.keyword_lock.locked()
        session.stop_worker()

    asyncio.run(run())


def test_delete_session_disconnect_during_settle_completes_teardown(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "1.0")
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        events: list[str] = []
        session.driver = SimpleNamespace(terminate=lambda: events.append("driver_terminate"))

        def slow_op():
            started.set()
            assert release.wait(timeout=3.0)
            return "ok"

        def close_app():
            events.append("close_app")
            return None

        _install_fake_keywords(
            monkeypatch,
            {"slow_op": slow_op, "close_and_terminate_app": close_app},
        )

        kw_task = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Slow Op", params=[]),
            )
        )
        await _wait_event(started)

        stop_task = asyncio.create_task(expose_api.delete_session(session.session_id))
        done, _ = await asyncio.wait({stop_task}, timeout=0.05)
        assert not done
        closing_task = session.get_closing_task()
        assert closing_task is not None
        assert session.is_closing()

        # Client disconnects from DELETE /stop while settling is in progress.
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task

        release.set()
        await asyncio.wait_for(asyncio.gather(kw_task, closing_task, return_exceptions=True), timeout=2.0)
        assert events == ["close_app", "driver_terminate"]
        assert expose_api.session_manager.get_session(session.session_id) is None
        session.stop_worker()

    asyncio.run(run())


def test_concurrent_device_stop_and_group_stop_no_double_teardown(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "2.0")
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)

        close_started = threading.Event()
        release_close = threading.Event()
        dev1_terminates: list[str] = []
        dev2_terminates: list[str] = []
        close_counts = {"calls": 0}

        dev1.driver = SimpleNamespace(terminate=lambda: dev1_terminates.append("dev1"))
        dev2.driver = SimpleNamespace(terminate=lambda: dev2_terminates.append("dev2"))

        def slow_close():
            close_counts["calls"] += 1
            if close_counts["calls"] == 1:
                close_started.set()
                assert release_close.wait(timeout=3.0)
            return None

        _install_fake_keywords(monkeypatch, {"close_and_terminate_app": slow_close})

        stop_dev1 = asyncio.create_task(expose_api.delete_session(dev1.session_id))
        await _wait_event(close_started)

        stop_group = asyncio.create_task(expose_api.delete_session(group.session_id))
        done, _ = await asyncio.wait({stop_group}, timeout=0.05)
        assert not done
        assert dev2.is_closing()

        release_close.set()
        res_dev1, res_group = await asyncio.wait_for(asyncio.gather(stop_dev1, stop_group), timeout=2.0)
        assert res_dev1.status == "terminated"
        assert res_group.status == "terminated"
        assert close_counts["calls"] == 2
        assert dev1_terminates == ["dev1"]
        assert dev2_terminates == ["dev2"]
        assert manager.get_session(group.session_id) is None

    asyncio.run(run())


def test_post_acquire_closing_and_abandoned_validation_rejects_queued_task(monkeypatch, driverless_session):
    async def run():
        session, release_first, calls, t1, t2 = await _start_first_and_queue_second(
            monkeypatch, driverless_session
        )

        # Mark session closing after t2 queued on request_lock.
        session.begin_closing()
        release_first.set()

        assert (await t1).data == {"result": "one"}
        with pytest.raises(HTTPException) as exc:
            await t2
        assert exc.value.status_code == 409
        assert calls == ["first"]
        assert not session.request_lock.locked()
        session.stop_worker()

    asyncio.run(run())


def test_cancelled_start_session_during_connect_quarantines_and_retrieves_exceptions(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        with _capture_loop_errors() as loop_errors:
            manager = SessionManager()
            group = driverless_session()
            dev1 = driverless_session()
            dev1.group = group
            dev1.device = "phone_a"
            group.devices = {"phone_a": dev1}
            manager.sessions[group.session_id] = group
            monkeypatch.setattr(expose_api, "session_manager", manager)

            terminated: list[str] = []
            dev1.driver = SimpleNamespace(terminate=lambda: terminated.append("terminated"))
            connect_started, release_connect, wedged_connect = _blocking_call(None)

            group.connect = wedged_connect  # type: ignore[method-assign]
            monkeypatch.setattr(manager, "create_session", lambda *_args, **_kwargs: group.session_id)

            config = expose_api.SessionConfig(
                devices={"phone_a": {"driver_sources": ["appium"], "elements_sources": ["appium_find_element"]}}
            )
            start_task = asyncio.create_task(expose_api.start_session(config))
            await _wait_event(connect_started)
            await _cancel_and_expect(start_task)

            assert group.is_quarantined()
            assert dev1.is_quarantined()
            assert terminated == []
            assert manager.get_session(group.session_id) is None

            release_connect.set()
            assert await group.await_inflight(2.0, include_group=True) is True
            assert await group.await_deferred_cleanup(2.0) is True
            gc.collect()
            await asyncio.wait_for(asyncio.to_thread(lambda: None), timeout=1.0)
            assert loop_errors == []
            group.stop_worker()
            dev1.stop_worker()

    asyncio.run(run())


def test_mcp_driver_read_cancellation_preserves_lock_and_rejects_conflict(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def slow_read(tag: str):
            calls.append(tag)
            started.set()
            assert release.wait(timeout=3.0)
            return "snapshot"

        read_task = asyncio.create_task(mcp_server._driver_read(session, slow_read, "first"))
        await _wait_event(started)

        read_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read_task

        assert session.keyword_lock.locked()
        assert session.has_abandoned_work()
        with pytest.raises(SessionConflictError):
            await mcp_server._driver_read(session, slow_read, "second")

        release.set()
        assert await session.await_inflight(2.0) is True
        assert not session.keyword_lock.locked()
        assert await mcp_server._driver_read(session, lambda tag: tag, "after") == "after"
        assert calls == ["first"]
        session.stop_worker()

    asyncio.run(run())


def test_element_data_schema_deepcopy_and_snapshot_thread_safety(monkeypatch, driverless_session):
    schema = ElementData.model_json_schema()
    assert "elements" in schema["properties"]
    assert "lock" not in schema["properties"]

    original = ElementData(elements={"token": ["abc"]})
    deep_copied = copy.deepcopy(original)
    model_copied = original.model_copy(deep=True)
    assert deep_copied.lock is not original.lock
    assert model_copied.lock is not original.lock

    deep_list = deep_copied.get_element("token")
    assert deep_list is not None
    deep_list.append("xyz")
    assert original.get_element("token") == ["abc"]

    model_list = model_copied.get_element("token")
    assert model_list is not None
    model_list.append("uvw")
    assert original.get_element("token") == ["abc"]

    session = _register_session(monkeypatch, driverless_session)
    shared = ElementData()
    session.elements = shared
    scoped = shared.for_device("dev1", {"dev1": {"own_var": "1"}})
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def _mutate(idx: int):
        try:
            barrier.wait(timeout=2.0)
            for n in range(50):
                shared.store(f"k_{idx}_{n % 4}", str(n))
                scoped.add_element("history", f"{idx}:{n}")
                _ = shared.snapshot()
                _ = scoped.snapshot()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_mutate, args=(i,), daemon=True) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)
        assert not t.is_alive()
    assert errors == []

    async def read_endpoint():
        resp = await expose_api.get_session_variables(session.session_id)
        assert isinstance(resp["variables"], dict)
        expected = [f"{idx}:{n}" for idx in range(4) for n in range(50)]
        assert sorted(resp["variables"]["history"]) == sorted(expected)
        session.stop_worker()

    asyncio.run(read_endpoint())


def test_event_ordering_and_metrics_cancelled_and_prompt_sse_exit(monkeypatch, driverless_session):
    assert server_metrics.keyword_result(asyncio.CancelledError()) == "cancelled"

    async def run():
        session = _register_session(monkeypatch, driverless_session)

        # Pre-set cancel flag prevents STATUS_RUNNING after cancellation.
        pre_cancelled = threading.Event()
        pre_cancelled.set()
        terminal_emitted = [False]
        pre_cancel_req = expose_api.ExecuteRequest(mode="keyword", keyword="Passing", params=[])
        with pytest.raises(asyncio.CancelledError):
            await expose_api._run_keyword_locked(
                session,
                session.session_id,
                pre_cancel_req,
                "exec-1",
                terminal_emitted,
                pre_cancelled,
            )
        assert _drain_events(session) == []

        # Idle event_generator exits promptly when _end(session) fires close waiters.
        async def drain_stream():
            return [chunk async for chunk in expose_api.event_generator(session)]

        stream_task = asyncio.create_task(drain_stream())
        done, _ = await asyncio.wait({stream_task}, timeout=0.05)
        assert not done

        expose_api.session_manager.sessions.pop(session.session_id, None)
        _end(session)
        streamed = await asyncio.wait_for(stream_task, timeout=1.0)
        assert streamed == []

    asyncio.run(run())


def test_lifespan_shutdown_waits_and_quarantines_wedged_device_subsession(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)

        terminated: list[str] = []
        dev1.driver = SimpleNamespace(terminate=lambda: terminated.append("dev1"))
        dev2.driver = SimpleNamespace(terminate=lambda: terminated.append("dev2"))

        started, release, wedged = _blocking_call("late")

        _install_fake_keywords(monkeypatch, {"wedged": wedged})
        running = asyncio.create_task(
            expose_api.execute_keyword(
                dev1.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Wedged", params=[]),
            )
        )
        await _wait_event(started)

        async def shutdown_app():
            async with expose_api._end_sessions_on_shutdown(expose_api.app):
                pass

        await asyncio.wait_for(shutdown_app(), timeout=1.0)
        assert dev1._tainted is True
        assert dev1.is_quarantined()
        assert terminated == ["dev2"]
        assert manager.get_session(group.session_id) is None

        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        release.set()
        assert await dev1.await_inflight(2.0) is True
        assert await dev1.await_deferred_cleanup(2.0) is True
        assert await group.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        dev1.stop_worker()

    asyncio.run(run())


def test_mcp_guarded_maps_session_conflict_to_busy_fail(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        started = threading.Event()
        release = threading.Event()

        def slow_read():
            started.set()
            assert release.wait(timeout=3.0)
            return "ok"

        read_task = asyncio.create_task(mcp_server._driver_read(session, slow_read))
        await _wait_event(started)
        read_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read_task

        async def noop(*_args):
            return b""

        slot = mcp_server._Slot(
            session=mcp_server.AgentSession(noop, noop, {}),
            shot=noop,
            owner="",
        )
        monkeypatch.setitem(mcp_server._STATES, session.session_id, slot)
        monkeypatch.setattr(mcp_server, "_caller", lambda: "")
        monkeypatch.setattr(mcp_server, "_reply", lambda lines, is_error=False: {"lines": list(lines), "is_error": is_error})

        captured_fails = []
        original_failure_reply = mcp_server._failure_reply

        def capture_reply(fail, more=()):
            captured_fails.append(fail)
            return original_failure_reply(fail, more)

        monkeypatch.setattr(mcp_server, "_failure_reply", capture_reply)

        async def conflicting_work(_sid, _slot):
            return await mcp_server._driver_read(session, slow_read)

        reply = await mcp_server._guarded(session.session_id, conflicting_work)
        assert reply["is_error"] is True
        assert len(captured_fails) == 1
        assert captured_fails[0].kind == "busy"

        release.set()
        assert await session.await_inflight(2.0) is True
        assert await session.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        session.stop_worker()

    asyncio.run(run())


def test_observe_keyword_records_cancelled_and_zero_errors_on_fallback_abort(monkeypatch, driverless_session):
    prometheus_client = pytest.importorskip("prometheus_client")

    async def run():
        instruments = server_metrics._Instruments(lambda: len(expose_api.session_manager.sessions), "0.0.0-test")
        monkeypatch.setattr(server_metrics, "_instruments", instruments)

        session, attempts = await _run_cancelled_fallback_click(
            monkeypatch, driverless_session, ["first", "second"]
        )
        assert attempts == ["first"]

        exposed = prometheus_client.generate_latest(instruments.registry).decode("utf-8")
        assert 'optics_keyword_duration_seconds_count{keyword="click_element",result="cancelled"} 1.0' in exposed
        assert 'optics_keyword_duration_seconds_count{keyword="click_element",result="error"}' not in exposed
        session.stop_worker()

    asyncio.run(run())


def test_element_data_model_copy_lock_sharing_and_deep_secrets_isolation():
    original = ElementData(elements={"token": ["abc"]}, secrets={"s1"})

    shallow = original.model_copy()
    assert shallow.elements is original.elements
    assert shallow.lock is original.lock

    deep_replaced = original.model_copy(deep=True, update={"elements": {"token": ["xyz"]}})
    assert deep_replaced.lock is not original.lock
    assert deep_replaced.secrets is not original.secrets
    deep_replaced.secrets.add("s2")
    assert "s2" not in original.secrets

    shallow_rebound = original.model_copy(update={"elements": {"token": ["other"]}})
    assert shallow_rebound.lock is not original.lock


def test_driver_worker_skips_queued_call_cancelled_before_start(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        first_started, first_release, first_fn = _blocking_call("first")
        calls: list[str] = []

        def queued_fn():
            calls.append("queued")
            return "second"

        worker = session._get_driver_worker()
        first_fut = worker.submit(lambda: (calls.append("first"), first_fn())[1])
        await _wait_event(first_started)

        queued_task = asyncio.create_task(
            session.run_locked(
                session.keyword_lock,
                lambda _cancel: session.run_on_driver_thread(queued_fn),
            )
        )
        done, _ = await asyncio.wait({queued_task}, timeout=0.05)
        assert not done

        await _cancel_and_expect(queued_task)
        first_release.set()
        assert await asyncio.wrap_future(first_fut) == "first"
        assert await session.await_inflight(2.0) is True
        assert calls == ["first"]
        assert not session.keyword_lock.locked()

        after = await session.run_locked(
            session.keyword_lock,
            lambda _cancel: session.run_on_driver_thread(lambda: "third"),
        )
        assert after == "third"
        session.stop_worker()

    asyncio.run(run())


def test_mcp_guarded_maps_http_409_to_busy_fail(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)

        async def noop(*_args):
            return b""

        slot = mcp_server._Slot(
            session=mcp_server.AgentSession(noop, noop, {}),
            shot=noop,
            owner="",
        )
        monkeypatch.setitem(mcp_server._STATES, session.session_id, slot)
        monkeypatch.setattr(mcp_server, "_caller", lambda: "")
        monkeypatch.setattr(mcp_server, "_reply", lambda lines, is_error=False: {"lines": list(lines), "is_error": is_error})

        captured_fails = []
        original_failure_reply = mcp_server._failure_reply

        def capture_reply(fail, more=()):
            captured_fails.append(fail)
            return original_failure_reply(fail, more)

        monkeypatch.setattr(mcp_server, "_failure_reply", capture_reply)

        async def raise_conflict(_sid, _slot):
            raise HTTPException(status_code=409, detail="Session busy")

        async def raise_bad_request(_sid, _slot):
            raise HTTPException(status_code=400, detail="Bad parameter")

        conflict_reply = await mcp_server._guarded(session.session_id, raise_conflict)
        assert conflict_reply["is_error"] is True
        assert captured_fails[-1].kind == "busy"
        assert captured_fails[-1].message == "Session busy"

        bad_reply = await mcp_server._guarded(session.session_id, raise_bad_request)
        assert bad_reply["is_error"] is True
        assert captured_fails[-1].kind == "other"
        session.stop_worker()

    asyncio.run(run())


def test_update_appium_settings_resolves_active_driver_under_lock_and_preserves_400(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        first_calls: list[dict] = []
        second_calls: list[dict] = []
        inst1 = SimpleNamespace(update_appium_settings=lambda settings: first_calls.append(settings))
        inst2 = SimpleNamespace(update_appium_settings=lambda settings: second_calls.append(settings))
        driver = SimpleNamespace(active_instance=inst1)
        session.driver = driver

        started = threading.Event()
        release = threading.Event()

        def fallback_switch():
            started.set()
            assert release.wait(timeout=3.0)
            driver.active_instance = inst2
            return "switched"

        _install_fake_keywords(monkeypatch, {"switch_op": fallback_switch})
        kw_task = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Switch Op", params=[]),
            )
        )
        await _wait_event(started)

        settings_req = expose_api.AppiumSettingsUpdate(settings={"ignoreUnimportantViews": True})
        settings_task = asyncio.create_task(expose_api.update_appium_settings(session.session_id, settings_req))
        done, _ = await asyncio.wait({settings_task}, timeout=0.05)
        assert not done

        release.set()
        await kw_task
        result = await settings_task
        assert result == {"settings": ["ignoreUnimportantViews"]}
        assert first_calls == []
        assert second_calls == [{"ignoreUnimportantViews": True}]

        driver.active_instance = SimpleNamespace()
        with pytest.raises(HTTPException) as exc:
            await expose_api.update_appium_settings(session.session_id, settings_req)
        assert exc.value.status_code == 400
        session.stop_worker()

    asyncio.run(run())


def test_quarantined_partial_stop_preserves_dir_inline_templates_and_idle_lock(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)
        group.idle.watch({"phone_a": (), "phone_b": ()})
        dev1.inline_templates["btn"] = os.path.join(group._session_dir, "btn.png")
        terminated: list[str] = []
        dev1.driver = SimpleNamespace(terminate=lambda: terminated.append("dev1"))
        dev2.driver = SimpleNamespace(terminate=lambda: terminated.append("dev2"))

        started = threading.Event()
        release = threading.Event()

        def blocked_on_device():
            started.set()
            assert release.wait(timeout=3.0)
            return "done"

        running = asyncio.create_task(
            dev1.run_locked(
                dev1.keyword_lock,
                lambda _cancel: dev1.run_on_driver_thread(dev1.on_device, blocked_on_device),
            )
        )
        await _wait_event(started)

        _install_fake_keywords(monkeypatch, {"close_and_terminate_app": lambda: terminated.append("close")})
        try:
            await asyncio.wait_for(expose_api.delete_session(dev1.session_id), timeout=1.0)
            assert dev1.is_quarantined()
            assert dev1.inline_templates == {"btn": os.path.join(group._session_dir, "btn.png")}
            assert terminated == []

            await asyncio.wait_for(expose_api.delete_session(dev2.session_id), timeout=1.0)
            assert manager.get_session(group.session_id) is None
            assert terminated == ["close", "dev2"]
            assert os.path.isdir(group._session_dir)
        finally:
            release.set()
            await running
            assert await dev1.await_inflight(2.0) is True
            assert await dev1.await_deferred_cleanup(2.0) is True
            assert await group.await_deferred_cleanup(2.0) is True
            await asyncio.sleep(0)
            dev1.stop_worker()
            shutil.rmtree(group._session_dir, ignore_errors=True)
            shutil.rmtree(dev1._session_dir, ignore_errors=True)
            shutil.rmtree(dev2._session_dir, ignore_errors=True)

    asyncio.run(run())


def test_settled_sibling_closes_when_budget_exhausted_and_connect_tracks_devices(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)
        terminated: list[str] = []
        sources_closed: list[str] = []
        dev1.driver = SimpleNamespace(terminate=lambda: terminated.append("dev1"))
        dev2.driver = SimpleNamespace(terminate=lambda: terminated.append("dev2"))
        dev2.optics = SimpleNamespace(close_element_sources=lambda: sources_closed.append("dev2"))

        started, release, wedged = _blocking_call("wedged")
        _install_fake_keywords(monkeypatch, {"wedged": wedged, "close_and_terminate_app": lambda: None})
        running = asyncio.create_task(
            expose_api.execute_keyword(
                dev1.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Wedged", params=[]),
            )
        )
        await _wait_event(started)

        try:
            await asyncio.wait_for(expose_api.delete_session(group.session_id), timeout=1.0)
            assert dev1.is_quarantined()
            assert not dev2._tainted
            assert not dev2.is_quarantined()
            assert terminated == ["dev2"]
            assert sources_closed == ["dev2"]
        finally:
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            release.set()
            assert await dev1.await_inflight(2.0) is True
            assert await dev1.await_deferred_cleanup(2.0) is True
            assert await group.await_deferred_cleanup(2.0) is True
            await asyncio.sleep(0)
            dev1.stop_worker()

        # Connection task on parent group protects device subsessions during shutdown
        manager2, group2, sub_a, _sub_b = _register_multi_device(monkeypatch, driverless_session)
        sub_terminated: list[str] = []
        sub_a.driver = SimpleNamespace(terminate=lambda: sub_terminated.append("sub_a"))
        conn_started, conn_release, wedged_connect = _blocking_call(None)
        group2.connect = wedged_connect  # type: ignore[method-assign]
        monkeypatch.setattr(manager2, "create_session", lambda *_args, **_kwargs: group2.session_id)

        cfg = expose_api.SessionConfig(
            devices={"phone_a": {"driver_sources": ["appium"], "elements_sources": ["appium_find_element"]}}
        )
        start_task = asyncio.create_task(expose_api.start_session(cfg))
        await _wait_event(conn_started)

        async def run_shutdown():
            async with expose_api._end_sessions_on_shutdown(expose_api.app):
                pass

        try:
            await asyncio.wait_for(run_shutdown(), timeout=1.0)
            assert sub_a.is_quarantined()
            assert sub_terminated == []
        finally:
            conn_release.set()
            try:
                await start_task
            except (asyncio.CancelledError, HTTPException):
                pass
            assert await group2.await_inflight(2.0, include_group=True) is True
            group2.stop_worker()

    asyncio.run(run())


def test_group_delete_waits_for_detached_device_stop_and_bounds_driver_terminate(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "1.0")
        manager, group, dev1, dev2 = _register_multi_device(monkeypatch, driverless_session)
        term_started, term_release, slow_term = _blocking_call(None)
        closed: list[str] = []
        dev1.driver = SimpleNamespace(terminate=lambda: (slow_term(), closed.append("dev1"))[1])
        dev2.driver = SimpleNamespace(terminate=lambda: closed.append("dev2"))
        _install_fake_keywords(monkeypatch, {"close_and_terminate_app": lambda: None})

        dev1_delete = asyncio.create_task(expose_api.delete_session(dev1.session_id))
        await _wait_event(term_started)
        assert manager.get_session(dev1.session_id) is None

        group_delete = asyncio.create_task(expose_api.delete_session(group.session_id))
        done, _ = await asyncio.wait({group_delete}, timeout=0.05)
        assert not done

        term_release.set()
        await dev1_delete
        await group_delete
        assert closed == ["dev1", "dev2"]

        # Bounded driver.terminate(): stalls past deadline yet preserves ownership and deduplicates teardown
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        session = _register_session(monkeypatch, driverless_session)
        stuck_started = threading.Event()
        stuck_release = threading.Event()
        term_calls: list[str] = []

        def wedged_terminate():
            term_calls.append("term")
            stuck_started.set()
            assert stuck_release.wait(timeout=3.0)

        session.driver = SimpleNamespace(terminate=wedged_terminate)
        monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
        monkeypatch.setattr(expose_api, "_session_owners", {session.session_id: "alice"})
        monkeypatch.setattr(expose_api, "_starting", {})

        try:
            await asyncio.wait_for(expose_api.delete_session(session.session_id), timeout=1.0)
            await _wait_event(stuck_started)

            token = expose_api._REST_REQUEST.set(True)
            try:
                assert expose_api._reserve_session("alice") is not None
                assert session.session_id in expose_api._session_owners
            finally:
                expose_api._REST_REQUEST.reset(token)

            await asyncio.wait_for(expose_api.delete_session(session.session_id), timeout=1.0)
            assert term_calls == ["term"]
        finally:
            stuck_release.set()
            pending = expose_api._pending_teardown_tasks()
            if pending:
                await asyncio.wait(pending, timeout=2.0)
            await asyncio.sleep(0)
            assert session.session_id not in expose_api._session_owners
            assert expose_api._pending_teardown_tasks() == []

        # Lifespan shutdown also bounds stalled driver.terminate()
        shutdown_session = _register_session(monkeypatch, driverless_session)
        sd_started, sd_release, sd_term = _blocking_call(None)
        shutdown_session.driver = SimpleNamespace(terminate=sd_term)

        async def shutdown_app():
            async with expose_api._end_sessions_on_shutdown(expose_api.app):
                pass

        try:
            await asyncio.wait_for(shutdown_app(), timeout=1.0)
            await _wait_event(sd_started)
        finally:
            sd_release.set()
            await asyncio.to_thread(expose_api._LIFECYCLE_EXECUTOR.submit(lambda: None).result, 2.0)

    asyncio.run(run())


def test_quarantined_session_releases_resources_and_ownership_after_settle(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "1")
        session = _register_session(monkeypatch, driverless_session)
        started, release, wedged = _blocking_call("done")
        term_calls: list[str] = []
        source_calls: list[str] = []
        session.driver = SimpleNamespace(terminate=lambda: term_calls.append("driver"))
        session.optics = SimpleNamespace(close_element_sources=lambda: source_calls.append("sources"))
        session.inline_templates["tmpl"] = os.path.join(session._session_dir, "tmpl.png")
        session_dir = session._session_dir
        monkeypatch.setattr(expose_api, "_session_owners", {session.session_id: "alice"})
        monkeypatch.setattr(expose_api, "_starting", {})

        _install_fake_keywords(monkeypatch, {"wedged": wedged})
        t_kw = asyncio.create_task(
            expose_api.execute_keyword(
                session.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Wedged", params=[]),
            )
        )
        await _wait_event(started)

        await asyncio.wait_for(expose_api.delete_session(session.session_id), timeout=1.0)
        assert term_calls == []
        assert source_calls == []
        assert os.path.isdir(session_dir)
        token = expose_api._REST_REQUEST.set(True)
        try:
            assert expose_api._reserve_session("alice") is not None
        finally:
            expose_api._REST_REQUEST.reset(token)

        release.set()
        assert await t_kw == expose_api.ExecutionResponse(
            execution_id=t_kw.result().execution_id,
            status=expose_api.STATUS_SUCCESS,
            data={"result": "done"},
        )
        assert await session.await_deferred_cleanup(2.0) is True
        await asyncio.sleep(0)
        _end(session)
        assert term_calls == ["driver"]
        assert source_calls == ["sources"]
        assert not os.path.exists(session_dir)
        assert session.inline_templates == {}
        assert session.session_id not in expose_api._session_owners

    asyncio.run(run())


def test_cancelled_start_quarantines_only_unsettled_device_app_launch(monkeypatch, driverless_session):
    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0.05")
        manager, group, dev_a, dev_b = _register_multi_device(monkeypatch, driverless_session)
        terminated: list[str] = []
        sources_closed: list[str] = []
        dev_a.driver = SimpleNamespace(terminate=lambda: terminated.append("dev_a"))
        dev_b.driver = SimpleNamespace(terminate=lambda: terminated.append("dev_b"))
        dev_a.optics = SimpleNamespace(close_element_sources=lambda: sources_closed.append("dev_a"))
        dev_b.optics = SimpleNamespace(close_element_sources=lambda: sources_closed.append("dev_b"))
        group.connect = lambda: None  # type: ignore[method-assign]
        monkeypatch.setattr(manager, "create_session", lambda *_args, **_kwargs: group.session_id)

        b_started, b_release, b_wedged_launch = _blocking_call("driver-b")
        dev_a.driver_id_tag = "dev_a"

        async def fake_launched(sid: str):
            kw = "Launch A" if sid == dev_a.session_id else "Launch B"
            res = await expose_api.execute_keyword(
                sid,
                expose_api.ExecuteRequest(mode="keyword", keyword=kw, params=[]),
            )
            return (res.data or {}).get("result")

        _install_fake_keywords(monkeypatch, {"launch_a": lambda: "driver-a", "launch_b": b_wedged_launch})
        monkeypatch.setattr(expose_api, "_launched", fake_launched)

        cfg = expose_api.SessionConfig(
            devices={
                "phone_a": {"driver_sources": ["appium"], "elements_sources": ["appium_find_element"]},
                "phone_b": {"driver_sources": ["appium"], "elements_sources": ["appium_find_element"]},
            }
        )
        start_task = asyncio.create_task(expose_api.start_session(cfg))
        await _wait_event(b_started)
        await _cancel_and_expect(start_task)
        if expose_api._stops:
            await asyncio.wait(list(expose_api._stops), timeout=2.0)

        assert not dev_a.is_quarantined()
        assert dev_b.is_quarantined()
        assert terminated == ["dev_a"]
        assert sources_closed == ["dev_a"]
        assert os.path.isdir(group._session_dir)

        b_release.set()
        assert await dev_b.await_deferred_cleanup(2.0) is True
        assert await group.await_deferred_cleanup(2.0) is True
        assert terminated == ["dev_a", "dev_b"]
        assert sources_closed == ["dev_a", "dev_b"]
        assert not os.path.exists(group._session_dir)

    asyncio.run(run())


def test_workspace_capture_stops_before_next_driver_read_on_cancel(monkeypatch, driverless_session):
    async def run():
        session = _register_session(monkeypatch, driverless_session)
        shot_started = threading.Event()
        shot_release = threading.Event()
        calls: list[str] = []

        def slow_shot():
            calls.append("screenshot")
            shot_started.set()
            assert shot_release.wait(timeout=3.0)
            return None

        fake_verifier = SimpleNamespace(
            _safe_capture_screenshot_np=slow_shot,
            _collect_interactive_elements=lambda *_args: calls.append("elements") or [],
            capture_pagesource=lambda: calls.append("pagesource") or "",
        )
        session.optics = SimpleNamespace(
            build=lambda cls: fake_verifier if cls is expose_api.Verifier else None,
            close_element_sources=lambda: None,
        )

        task = asyncio.create_task(
            expose_api._gather_workspace_data(session, include_source=True, filter_config=None)
        )
        await _wait_event(shot_started)
        await _cancel_and_expect(task)

        assert session.keyword_lock.locked()
        assert calls == ["screenshot"]

        shot_release.set()
        assert await session.await_inflight(2.0) is True
        assert not session.keyword_lock.locked()
        assert calls == ["screenshot"]
        session.stop_worker()

    asyncio.run(run())


def test_settle_timeout_validation_and_lifespan_waits_for_delete_stop_task(monkeypatch, driverless_session):
    monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "0")
    assert expose_api._settle_timeout_s() == 0.0
    monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "2.5")
    assert expose_api._settle_timeout_s() == 2.5
    monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "-3")
    assert expose_api._settle_timeout_s() == 0.0

    for bad in ("nan", "inf", "-inf", "1e999", "-1e999"):
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, bad)
        with pytest.raises(OpticsError):
            expose_api._settle_timeout_s()

    async def run():
        monkeypatch.setenv(expose_api.ENV_SETTLE_TIMEOUT_S, "1.0")
        session = _register_session(monkeypatch, driverless_session)
        term_started, term_release, slow_term = _blocking_call(None)
        term_finished: list[str] = []
        session.driver = SimpleNamespace(terminate=lambda: (slow_term(), term_finished.append("done"))[1])
        _install_fake_keywords(monkeypatch, {"close_and_terminate_app": lambda: None})

        delete_task = asyncio.create_task(expose_api.delete_session(session.session_id))
        await _wait_event(term_started)
        assert expose_api.session_manager.get_session(session.session_id) is None

        async def shutdown_app():
            async with expose_api._end_sessions_on_shutdown(expose_api.app):
                pass

        shutdown_task = asyncio.create_task(shutdown_app())
        done, _ = await asyncio.wait({shutdown_task}, timeout=0.05)
        assert not done

        term_release.set()
        await asyncio.wait_for(shutdown_task, timeout=1.0)
        await asyncio.wait_for(delete_task, timeout=1.0)
        assert term_finished == ["done"]
        assert list(expose_api._stops) == []

    asyncio.run(run())


def test_single_attempt_cancel_records_cancelled_skips_store_and_preserves_sse_and_worker_retirement(
    monkeypatch, driverless_session
):
    prometheus_client = pytest.importorskip("prometheus_client")

    async def run():
        instruments = server_metrics._Instruments(lambda: len(expose_api.session_manager.sessions), "0.0.0-test")
        monkeypatch.setattr(server_metrics, "_instruments", instruments)

        # Late success after cancel on single attempt: metric=cancelled, no stored element.
        s1 = _register_session(monkeypatch, driverless_session)
        ok_started, ok_release, ok_kw = _blocking_call("secret-val")
        _install_fake_keywords(monkeypatch, {"store_op": ok_kw})
        t_ok = asyncio.create_task(
            expose_api.execute_keyword(
                s1.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Store Op", params=["${saved}"]),
            )
        )
        await _wait_event(ok_started)
        await _cancel_and_expect(t_ok)
        ok_release.set()
        assert await s1.await_inflight(2.0) is True
        assert s1.elements.get_element("saved") is None
        assert [e["status"] for e in _drain_events(s1)] == [expose_api.STATUS_RUNNING, expose_api.STATUS_CANCELLED]

        # Late error after cancel on single attempt: metric=cancelled, not fail/error.
        s2 = _register_session(monkeypatch, driverless_session)
        fail_started = threading.Event()
        fail_release = threading.Event()

        def late_fail():
            fail_started.set()
            assert fail_release.wait(timeout=3.0)
            raise OpticsError(Code.E0201, "boom")

        _install_fake_keywords(monkeypatch, {"fail_op": late_fail})
        t_fail = asyncio.create_task(
            expose_api.execute_keyword(
                s2.session_id,
                expose_api.ExecuteRequest(mode="keyword", keyword="Fail Op", params=[]),
            )
        )
        await _wait_event(fail_started)
        await _cancel_and_expect(t_fail)
        fail_release.set()
        assert await s2.await_inflight(2.0) is True

        exposed = prometheus_client.generate_latest(instruments.registry).decode("utf-8")
        assert 'optics_keyword_duration_seconds_count{keyword="store_op",result="cancelled"} 1.0' in exposed
        assert 'optics_keyword_duration_seconds_count{keyword="fail_op",result="cancelled"} 1.0' in exposed
        assert 'keyword="store_op",result="pass"' not in exposed
        assert 'keyword="fail_op",result="fail"' not in exposed

        # Heartbeat timeout race in _next_session_event keeps completed get_task event.
        expose_api.session_manager.sessions[s1.session_id] = s1
        closed = asyncio.Event()
        real_wait = asyncio.wait

        async def fake_wait_timeout(fs, *args, **kwargs):
            await real_wait(fs, *args, **kwargs)
            raise TimeoutError

        monkeypatch.setattr(expose_api.asyncio, "wait", fake_wait_timeout)
        original_get = s1.event_queue.get

        async def late_put_get():
            s1.event_queue.put_nowait({"status": "queued_late"})
            return await original_get()

        monkeypatch.setattr(s1.event_queue, "get", late_put_get)
        got_event, event_payload = await expose_api._next_session_event(s1, closed, 0.05)
        assert got_event is True
        assert event_payload == {"status": "queued_late"}

        # Worker retirement after stop_worker() rejects late worker creation.
        s3 = _register_session(monkeypatch, driverless_session)
        s3.stop_worker()
        with pytest.raises(RuntimeError):
            s3._get_driver_worker()
        s1.stop_worker()
        s2.stop_worker()

    asyncio.run(run())


def test_event_sdk_quarantine_flush_and_deepcopy_device_values_lock(driverless_session):
    # EventSDK.send_all_events preserves events captured mid-send
    session = driverless_session()
    sdk = EventSDK(session.config_handler)
    sdk.all_events = [{"id": 1}, {"id": 2}]
    sending = threading.Event()
    release_send = threading.Event()
    sent_batches: list[list[dict]] = []

    def fake_send_batch(batch):
        sent_batches.append(list(batch))
        sending.set()
        assert release_send.wait(timeout=3.0)
        return True

    sdk.send_batch_events = fake_send_batch  # type: ignore[method-assign]
    flusher = threading.Thread(target=sdk.send_all_events, daemon=True)
    flusher.start()
    assert sending.wait(timeout=2.0)

    with sdk._events_lock:
        sdk.all_events.append({"id": 3})
    release_send.set()
    flusher.join(timeout=3.0)
    assert not flusher.is_alive()
    assert sdk.all_events == [{"id": 3}]
    assert sent_batches == [[{"id": 1}, {"id": 2}]]

    # ElementData.__deepcopy__ serializes device-scoped copies with concurrent remove_element
    shared = ElementData()
    for i in range(100):
        shared.store(f"k{i}", "v")
    scoped = shared.for_device("dev1", {"dev1": {"own": "1"}})
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _remover():
        try:
            barrier.wait(timeout=2.0)
            for i in range(100):
                shared.remove_element(f"k{i}")
        except Exception as exc:
            errors.append(exc)

    def _copier():
        try:
            barrier.wait(timeout=2.0)
            for _ in range(25):
                _ = copy.deepcopy(scoped)
        except Exception as exc:
            errors.append(exc)

    t_rem = threading.Thread(target=_remover, daemon=True)
    t_cpy = threading.Thread(target=_copier, daemon=True)
    t_rem.start()
    t_cpy.start()
    t_rem.join(timeout=3.0)
    t_cpy.join(timeout=3.0)
    assert not t_rem.is_alive()
    assert not t_cpy.is_alive()
    assert errors == []
    session.stop_worker()
