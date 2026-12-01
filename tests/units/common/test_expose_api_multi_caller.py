import asyncio
import base64
import json
import pathlib
import threading
from types import SimpleNamespace
import cv2
import httpx2
import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.error import Code, OpticsError


@pytest.fixture
def client():
    return TestClient(expose_api.app)


@pytest.fixture(autouse=True)
def _clean_sessions():
    yield
    expose_api.session_manager.terminate_all()
    expose_api.workspace_hashes.clear()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_api_tokens_parses_pairs_and_json(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a==, bob:tok-b==, carol=a:b")
    assert http_guard.api_tokens() == {"alice": "tok-a==", "bob": "tok-b==", "carol": "a:b"}
    assert http_guard.authenticate_token("tok-a==") == "alice"
    assert http_guard.authenticate_token("tok-b==") == "bob"
    assert http_guard.authenticate_token("a:b") == "carol"
    assert http_guard.authenticate_token("nope") is None
    assert http_guard.has_api_auth() is True

    monkeypatch.setenv(http_guard.ENV_API_TOKENS, json.dumps({"carol": "tok-c"}))
    assert http_guard.api_tokens() == {"carol": "tok-c"}
    assert http_guard.authenticate_token("tok-c") == "carol"

    monkeypatch.delenv(http_guard.ENV_API_TOKENS)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "legacy-tok")
    assert http_guard.authenticate_token("legacy-tok") == http_guard.DEFAULT_CALLER_ID
    assert http_guard.has_api_auth() is True


@pytest.mark.parametrize("bad_value", ["no-separator", "alice=", "=tok", "{bad-json", '["a"]', '{"alice": ""}'])
def test_api_tokens_rejects_malformed_values(monkeypatch, bad_value):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, bad_value)
    with pytest.raises(OpticsError) as err:
        http_guard.api_tokens()
    assert err.value.code == Code.E0501


@pytest.mark.parametrize("bad_limit", ["0", "-2", "abc"])
def test_limit_env_vars_reject_non_positive_values(monkeypatch, bad_limit):
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, bad_limit)
    with pytest.raises(OpticsError) as err:
        http_guard.max_sessions()
    assert err.value.code == Code.E0501


def test_per_caller_auth_and_session_isolation(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a,bob=tok-b")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    assert client.get("/health").status_code == 200
    assert client.get("/v1/sessions").status_code == 401
    assert client.get("/v1/sessions", headers=_headers("wrong")).status_code == 401

    alice_resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert alice_resp.status_code == 200
    alice_sid = alice_resp.json()["session_id"]

    bob_resp = client.post("/v1/sessions/start", json={}, headers=_headers("tok-b"))
    assert bob_resp.status_code == 200
    bob_sid = bob_resp.json()["session_id"]

    alice_list = client.get("/v1/sessions", headers=_headers("tok-a")).json()["sessions"]
    bob_list = client.get("/v1/sessions", headers=_headers("tok-b")).json()["sessions"]
    assert [s["session_id"] for s in alice_list] == [alice_sid]
    assert [s["session_id"] for s in bob_list] == [bob_sid]
    assert alice_list[0]["owner"] == "alice"

    # Bob cannot read, mutate, or stop Alice's session
    assert client.get(f"/v1/sessions/{alice_sid}/variables", headers=_headers("tok-b")).status_code == 403
    assert client.get(f"/v1/sessions/{alice_sid}/screenshot", headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/action", json={"mode": "keyword", "keyword": "capture_screenshot", "params": []}, headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/templates", json={"name": "btn", "image_base64": "aGVsbG8="}, headers=_headers("tok-b")).status_code == 403
    assert client.put(f"/v1/sessions/{alice_sid}/popup_rules", json={"popup_rules": []}, headers=_headers("tok-b")).status_code == 403
    assert client.put(f"/v1/sessions/{alice_sid}/modules", json={}, headers=_headers("tok-b")).status_code == 403
    assert client.post(f"/v1/sessions/{alice_sid}/api", json={"api": {"collections": {}}}, headers=_headers("tok-b")).status_code == 403
    assert client.delete(f"/v1/sessions/{alice_sid}/stop", headers=_headers("tok-b")).status_code == 403

    # Alice can still access and stop her own session
    assert client.get(f"/v1/sessions/{alice_sid}/variables", headers=_headers("tok-a")).status_code == 200
    assert client.delete(f"/v1/sessions/{alice_sid}/stop", headers=_headers("tok-a")).status_code == 200


def test_per_caller_and_global_session_limits(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a,bob=tok-b,carol=tok-c")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "2")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-a")).status_code == 200
    r_alice2 = client.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
    assert r_alice2.status_code == 429

    assert client.post("/v1/sessions/start", json={}, headers=_headers("tok-b")).status_code == 200
    r_carol = client.post("/v1/sessions/start", json={}, headers=_headers("tok-c"))
    assert r_carol.status_code == 429


def test_idle_session_reaping_skips_busy_sessions_and_frees_idle_ones(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")

    real_execute = expose_api.execute_keyword

    async def fake_launch(session_id, request):
        if request.keyword == expose_api.KEYWORD_LAUNCH_APP:
            return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": f"driver-{session_id}"})
        return await real_execute(session_id, request)

    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    in_driver = threading.Event()
    release_driver = threading.Event()
    timed_out: list[str] = []

    def slow_settings(_settings):
        in_driver.set()
        if not release_driver.wait(5):
            timed_out.append("slow_settings")

    async def run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=expose_api.app),
            base_url="http://testserver",
        ) as ac:
            started = await ac.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
            assert started.status_code == 200
            sid1 = started.json()["session_id"]

            session1 = expose_api.session_manager.get_session(sid1)
            assert session1 is not None
            session1.driver = SimpleNamespace(
                active_instance=SimpleNamespace(update_appium_settings=slow_settings),
                instances=[],
            )

            in_flight = asyncio.ensure_future(
                ac.put(
                    f"/v1/sessions/{sid1}/appium_settings",
                    json={"settings": {"autoClickAlertSelector": "x"}},
                    headers=_headers("tok-a"),
                )
            )
            try:
                assert await asyncio.to_thread(in_driver.wait, 5)

                # While the driver operation is held open and clock advances past TTL, list/start must not reap it
                session1.last_active_at -= 20.0
                listed = await ac.get("/v1/sessions", headers=_headers("tok-a"))
                assert [s["session_id"] for s in listed.json()["sessions"]] == [sid1]
                assert (await ac.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))).status_code == 429
            finally:
                release_driver.set()

            settings_resp = await in_flight
            assert settings_resp.status_code == 200

            # Immediately after completion, activity is refreshed so listing keeps sid1 alive
            listed_after = await ac.get("/v1/sessions", headers=_headers("tok-a"))
            assert [s["session_id"] for s in listed_after.json()["sessions"]] == [sid1]

            # After the next idle interval past TTL, starting a new session reaps sid1
            session1.last_active_at -= 20.0
            started2 = await ac.post("/v1/sessions/start", json={}, headers=_headers("tok-a"))
            assert started2.status_code == 200
            assert started2.json()["session_id"] != sid1
            assert expose_api.session_manager.get_session(sid1) is None

    asyncio.run(run())
    assert not timed_out


def test_appium_settings_repeated_cancellation_keeps_session_busy_until_worker_exits(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")
    in_driver = threading.Event()
    release_driver = threading.Event()
    timed_out: list[str] = []

    def slow_settings(_settings):
        in_driver.set()
        if not release_driver.wait(5):
            timed_out.append("slow_settings")

    sid = expose_api.session_manager.create_session(
        expose_api.Config(), None, None, None, None, owner="alice"
    )
    session = expose_api.session_manager.get_session(sid)
    assert session is not None
    session.driver = SimpleNamespace(
        active_instance=SimpleNamespace(update_appium_settings=slow_settings),
        instances=[],
    )

    async def run():
        tok = http_guard.current_caller_id.set("alice")
        try:
            task = asyncio.ensure_future(
                expose_api.update_appium_settings(sid, expose_api.AppiumSettingsUpdate(settings={"a": 1}))
            )
            try:
                assert await asyncio.to_thread(in_driver.wait, 5)
                task.cancel()
                await asyncio.wait([task], timeout=0.05)
                # Second cancellation while worker thread is still running must not drop activity
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                session.last_active_at -= 20.0
                assert expose_api.session_manager.reap_idle_sessions(10.0) == []
                assert session.is_busy is True
            finally:
                release_driver.set()

            if expose_api._BACKGROUND_WORKERS:
                await asyncio.gather(*list(expose_api._BACKGROUND_WORKERS), return_exceptions=True)
            assert session.is_busy is False
        finally:
            http_guard.current_caller_id.reset(tok)

    asyncio.run(run())
    assert not timed_out


def test_upload_template_cancellation_keeps_activity_until_write_and_registration_complete(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")
    in_write = threading.Event()
    release_write = threading.Event()
    timed_out: list[str] = []
    real_write = expose_api._write_bytes_to_path

    def slow_write(path, data):
        in_write.set()
        if not release_write.wait(5):
            timed_out.append("slow_write")
        real_write(path, data)

    monkeypatch.setattr(expose_api, "_write_bytes_to_path", slow_write)

    sid = expose_api.session_manager.create_session(
        expose_api.Config(), None, None, None, None, owner="alice"
    )
    session = expose_api.session_manager.get_session(sid)
    assert session is not None
    png_bytes = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    payload = expose_api.TemplateUploadRequest(
        name="btn",
        image_base64=base64.b64encode(png_bytes).decode("ascii"),
    )

    async def run():
        tok = http_guard.current_caller_id.set("alice")
        try:
            task = asyncio.ensure_future(expose_api.upload_template(sid, payload))
            try:
                assert await asyncio.to_thread(in_write.wait, 5)
                task.cancel()
                await asyncio.wait([task], timeout=0.05)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                session.last_active_at -= 20.0
                assert expose_api.session_manager.reap_idle_sessions(10.0) == []
                assert session.is_busy is True
            finally:
                release_write.set()

            if expose_api._BACKGROUND_WORKERS:
                await asyncio.gather(*list(expose_api._BACKGROUND_WORKERS), return_exceptions=True)
            assert session.is_busy is False
            assert "btn" in session.inline_templates
            assert pathlib.Path(session.inline_templates["btn"]).read_bytes() == png_bytes
        finally:
            http_guard.current_caller_id.reset(tok)

    asyncio.run(run())
    assert not timed_out


def test_reaping_offloads_slow_cleanup_off_event_loop(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice=tok-a,bob=tok-b")
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")

    in_terminate = threading.Event()
    release_terminate = threading.Event()
    timed_out: list[str] = []

    def slow_terminate():
        in_terminate.set()
        if not release_terminate.wait(5):
            timed_out.append("slow_terminate")

    sid_idle = expose_api.session_manager.create_session(
        expose_api.Config(), None, None, None, None, owner="alice"
    )
    idle_session = expose_api.session_manager.get_session(sid_idle)
    assert idle_session is not None
    idle_session.driver = SimpleNamespace(instances=[SimpleNamespace(terminate=slow_terminate)])
    idle_session.last_active_at -= 20.0

    sid_bob = expose_api.session_manager.create_session(
        expose_api.Config(), None, None, None, None, owner="bob"
    )

    async def run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=expose_api.app),
            base_url="http://testserver",
        ) as ac:
            reap_task = asyncio.ensure_future(ac.get("/v1/sessions", headers=_headers("tok-a")))
            try:
                assert await asyncio.to_thread(in_terminate.wait, 5)
                # Unrelated event-loop requests complete without waiting on slow driver termination
                bob_vars = await asyncio.wait_for(
                    ac.get(f"/v1/sessions/{sid_bob}/variables", headers=_headers("tok-b")),
                    timeout=1.0,
                )
                assert bob_vars.status_code == 200
            finally:
                release_terminate.set()

            alice_list = await reap_task
            assert alice_list.status_code == 200
            assert alice_list.json()["sessions"] == []

    asyncio.run(run())
    assert not timed_out


def test_session_startup_is_protected_from_reaping_until_launch_completes(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_SESSION_IDLE_TTL_S, "10")
    in_launch = threading.Event()
    release_launch = threading.Event()
    timed_out: list[str] = []

    async def slow_launch(session_id, request):
        session = expose_api.session_manager.get_session(session_id)
        assert session is not None
        assert session.is_busy is True
        session.last_active_at -= 20.0
        in_launch.set()
        if not await asyncio.to_thread(release_launch.wait, 5):
            timed_out.append("slow_launch")
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": "driver-1"})

    monkeypatch.setattr(expose_api, "execute_keyword", slow_launch)

    async def run():
        tok = http_guard.current_caller_id.set("alice")
        try:
            start_task = asyncio.ensure_future(expose_api.create_session(expose_api.SessionConfig()))
            try:
                assert await asyncio.to_thread(in_launch.wait, 5)
                # Published session cannot be reaped while launch is in progress
                assert expose_api.session_manager.reap_idle_sessions(10.0) == []
            finally:
                release_launch.set()
            res = await start_task
            session = expose_api.session_manager.get_session(res.session_id)
            assert session is not None
            assert session.is_busy is False
            # Once idle past TTL after startup finished, it becomes eligible for reaping
            session.last_active_at -= 20.0
            assert expose_api.session_manager.reap_idle_sessions(10.0) == [res.session_id]
        finally:
            http_guard.current_caller_id.reset(tok)

    asyncio.run(run())
    assert not timed_out


def test_concurrent_session_starts_respect_cap_and_cancellation(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS_PER_CALLER, "1")
    monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")

    started = threading.Event()
    finish = threading.Event()
    timed_out: list[str] = []
    real_create = expose_api.session_manager.create_session

    def slow_create(*args, **kwargs):
        started.set()
        if not finish.wait(5):
            timed_out.append("slow_create")
        return real_create(*args, **kwargs)

    async def fake_launch(session_id, request):
        return expose_api.ExecutionResponse(execution_id="exec-1", status="SUCCESS", data={"result": "driver-1"})

    monkeypatch.setattr(expose_api.session_manager, "create_session", slow_create)
    monkeypatch.setattr(expose_api, "execute_keyword", fake_launch)

    async def run():
        tok = http_guard.current_caller_id.set("alice")
        try:
            req1 = asyncio.ensure_future(expose_api.create_session(expose_api.SessionConfig()))
            try:
                assert await asyncio.to_thread(started.wait, 5)

                # While req1 is constructing in the worker thread, a concurrent start for Alice is rejected
                call_concurrent = expose_api.create_session(expose_api.SessionConfig())
                with pytest.raises(HTTPException) as err:
                    await call_concurrent
                assert err.value.status_code == 429

                # Cancelling req1 while its worker thread is still running keeps the slot reserved
                req1.cancel()
                await asyncio.wait([req1], timeout=0.05)
                call_during_cancel = expose_api.create_session(expose_api.SessionConfig())
                with pytest.raises(HTTPException) as err_during_cancel:
                    await call_during_cancel
                assert err_during_cancel.value.status_code == 429
            finally:
                finish.set()

            with pytest.raises(asyncio.CancelledError):
                await req1

            res = await expose_api.create_session(expose_api.SessionConfig())
            assert expose_api.session_manager.get_session(res.session_id) is not None
        finally:
            http_guard.current_caller_id.reset(tok)

    asyncio.run(run())
    assert expose_api.session_manager.count_sessions(owner="alice") == 1
    assert not timed_out
