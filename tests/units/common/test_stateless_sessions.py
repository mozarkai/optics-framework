import asyncio
import base64
import contextlib
import socket
import threading
import time
from pathlib import Path

import cv2
import httpx2 as httpx
import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from requests.exceptions import ConnectionError as RequestsConnectionError

appium_webdriver = pytest.importorskip("appium.webdriver")
selenium_exceptions = pytest.importorskip("selenium.common.exceptions")
InvalidSessionIdException = selenium_exceptions.InvalidSessionIdException
WebDriverException = selenium_exceptions.WebDriverException

from optics_framework.common import expose_api  # noqa: E402
from optics_framework.common.config_handler import Config, ConfigHandler, env_names  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.eventSDK import EventSDK  # noqa: E402
from optics_framework.common.instance_fallback import InstanceFallback  # noqa: E402
from optics_framework.common.models import (  # noqa: E402
    ApiCollection,
    ApiData,
    ApiDefinition,
    DriverBinding,
    ElementData,
    ErrorDefinitions,
    RequestDefinition,
    SessionState,
    SessionStatus,
)
from optics_framework.common.optics_builder import OpticsBuilder  # noqa: E402
from optics_framework.common.session_manager import (  # noqa: E402
    ENV_SESSION_STORE,
    InMemorySessionStore,
    SessionConflictError,
    SessionManager,
    SessionOwnedElsewhere,
    create_session_store,
)
from optics_framework.engines.drivers.appium import Appium  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
from tests.units.fake_appium import AppiumServer  # noqa: E402

ANDROID_CAPS = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "com.example.shop",
    "appium:udid": "emulator-5554",
}

PAGE_XML = '<hierarchy><android.widget.Button text="Pay" resource-id="com.example.shop:id/pay" bounds="[10,20][110,80]" displayed="true"/></hierarchy>'


def _textured_screen_and_patch() -> tuple[str, str]:
    screen = np.zeros((64, 64, 3), np.uint8)
    patch = np.zeros((16, 16, 3), np.uint8)
    for y in range(16):
        for x in range(16):
            patch[y, x] = ((x * 16) % 256, (y * 16) % 256, 200 if (x + y) % 2 == 0 else 40)
    screen[20:36, 20:36] = patch
    screen_b64 = base64.b64encode(cv2.imencode(".png", screen)[1].tobytes()).decode("ascii")
    patch_b64 = base64.b64encode(cv2.imencode(".png", patch)[1].tobytes()).decode("ascii")
    return screen_b64, patch_b64


def _remote_with_screenshot(server: AppiumServer, screen_b64: str):
    base_cls = server.remote

    class RemoteWithScreenshot(base_cls):
        def get_screenshot_as_base64(self):
            return screen_b64

    return RemoteWithScreenshot


@pytest.fixture
def isolated_manager(monkeypatch):
    manager = SessionManager(store=InMemorySessionStore(), instance_id="api-worker-1")
    monkeypatch.setattr(expose_api, "session_manager", manager)
    yield manager
    manager.terminate_all()


def test_session_export_migrate_and_import_preserves_appium_session_and_state(monkeypatch, isolated_manager):
    screen_b64, patch_b64 = _textured_screen_and_patch()
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server, screen_b64))

    with TestClient(expose_api.app) as client:
        start = client.post(
            "/v1/sessions/start",
            json={
                "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
                "elements_sources": ["appium_page_source", "appium_screenshot"],
                "image_detection": ["templatematch"],
            },
        )
        assert start.status_code == 200
        sid = start.json()["session_id"]
        owner_token = start.json()["session_token"]
        assert start.json()["driver_id"] == "session-1"
        assert owner_token
        assert server.sessions == 1

        assert client.post(
            f"/v1/sessions/{sid}/templates",
            json={"name": "badge_img.png", "image_base64": patch_b64},
        ).status_code == 200

        assert client.put(
            f"/v1/sessions/{sid}/modules",
            json={
                "modules_csv": "module_name,module_step,param_1\nPayFlow,press element,${pay_btn}\n",
                "elements_csv": "Element_Name,Element_ID\npay_btn,Pay\n",
            },
        ).status_code == 200

        assert client.post(
            f"/v1/sessions/{sid}/action",
            json={"mode": "keyword", "keyword": "evaluate", "params": ["${total}", "21 + 21"]},
        ).status_code == 200
        assert client.post(
            f"/v1/sessions/{sid}/action",
            json={"mode": "keyword", "keyword": "evaluate", "params": ["${api_token}", "'tok-secret-99'"]},
        ).status_code == 200

        session_obj = isolated_manager.get_session(sid)
        assert session_obj is not None
        session_obj.state.metadata["workspace_hash"] = "sha256-frame-1"
        isolated_manager.sync_state(sid)

        exported = client.post(
            f"/v1/sessions/{sid}/export",
            headers={"X-Optics-Session-Token": owner_token},
        )
        assert exported.status_code == 200
        payload = exported.json()
        assert payload["driver_binding"]["driver_type"] == "appium"
        assert payload["driver_binding"]["migratable"] is True
        assert payload["driver_binding"]["reattach_handle"] == "session-1"
        assert payload["driver_binding"]["device_id"] == "emulator-5554"
        assert payload["metadata"]["workspace_hash"] == "sha256-frame-1"
        assert "_owner_token_hash" not in payload["metadata"]
        assert "badge_img.png" in payload["inline_templates"]

        migrated = client.post(
            f"/v1/sessions/{sid}/migrate",
            headers={"X-Optics-Session-Token": owner_token},
        )
        assert migrated.status_code == 200
        assert migrated.json()["status"] == SessionStatus.DETACHED.value
        assert sid not in isolated_manager.sessions
        assert server.commands("quit") == []

        reimported = client.post("/v1/sessions/import", json=payload)
        assert reimported.status_code == 200
        assert reimported.json()["session_id"] == sid
        assert reimported.json()["driver_id"] == "session-1"
        assert server.sessions == 1

        restored_session = isolated_manager.get_session(sid)
        assert restored_session is not None
        assert restored_session.state.metadata["workspace_hash"] == "sha256-frame-1"
        assert "tok-secret-99" in restored_session.elements.secrets

        # Behavioral verification: imported inline template resolves through image detection keyword.
        img_check = client.post(
            f"/v1/sessions/{sid}/action",
            json={"mode": "keyword", "keyword": "assert_visibility", "params": ["badge_img.png", "1"]},
        )
        assert img_check.status_code == 200, img_check.text
        assert img_check.json()["data"]["result"] is True

        variables = client.get(f"/v1/sessions/{sid}/variables")
        assert variables.status_code == 200
        assert variables.json()["variables"]["total"] == ["42"]
        assert variables.json()["variables"]["pay_btn"] == ["Pay"]

        driver_check = client.get(f"/v1/sessions/{sid}/driver-id")
        assert driver_check.status_code == 200
        assert driver_check.json()["data"]["result"] == "session-1"

        elements_resp = client.get(f"/v1/sessions/{sid}/elements", params={"compact": "true"})
        assert elements_resp.status_code == 200
        assert any("Pay" in str(el) for el in elements_resp.json()["data"]["result"])
        assert server.sessions == 1

        stop = client.delete(f"/v1/sessions/{sid}/stop")
        assert stop.status_code == 200
        assert server.commands("quit") == [("quit",)]
        assert isolated_manager.store.get_state(sid) is None


def test_create_session_store_selects_memory_and_refuses_unknown(monkeypatch):
    monkeypatch.setenv(ENV_SESSION_STORE, "memory")
    assert isinstance(create_session_store(), InMemorySessionStore)
    with pytest.raises(OpticsError) as err:
        create_session_store("redis-unsupported")
    assert err.value.code == Code.E0501


@contextlib.contextmanager
def _running_expose_api():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    port = sock.getsockname()[1]
    config = uvicorn.Config(expose_api.app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    try:
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not server.started:
            raise RuntimeError(f"Test Uvicorn server did not start on port {port} within deadline")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


@pytest.mark.asyncio
async def test_migrate_refuses_while_sse_stream_is_open(monkeypatch, isolated_manager):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    with _running_expose_api() as base_url:
        async with httpx.AsyncClient(base_url=base_url) as client:
            start = await client.post(
                "/v1/sessions/start",
                json={
                    "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
                    "elements_sources": [],
                },
            )
            assert start.status_code == 200
            sid = start.json()["session_id"]
            owner_token = start.json()["session_token"]

            matched_line: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            reader: asyncio.Task[None] | None = None
            try:
                async with client.stream("GET", f"/v1/sessions/{sid}/events") as sse:
                    assert sse.status_code == 200

                    async def _consume_sse() -> None:
                        async for line in sse.aiter_lines():
                            if (
                                not matched_line.done()
                                and line.startswith("data:")
                                and '"execution_id": "unknown"' not in line
                                and '"status": "SUCCESS"' in line
                                and "evaluate" in line
                            ):
                                matched_line.set_result(line)

                    reader = asyncio.create_task(_consume_sse())
                    await asyncio.sleep(0)
                    act = await client.post(
                        f"/v1/sessions/{sid}/action",
                        json={"mode": "keyword", "keyword": "evaluate", "params": ["${x}", "1 + 1"]},
                    )
                    assert act.status_code == 200
                    data_line = await asyncio.wait_for(asyncio.shield(matched_line), timeout=5.0)
                    assert "SUCCESS" in data_line

                    blocked = await client.post(
                        f"/v1/sessions/{sid}/migrate",
                        headers={"X-Optics-Session-Token": owner_token},
                    )
                    assert blocked.status_code == 409
            finally:
                if reader is not None:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reader

            # Wait briefly for SSE disconnect cleanup to release busy count.
            for _ in range(50):
                migrated = await client.post(
                    f"/v1/sessions/{sid}/migrate",
                    headers={"X-Optics-Session-Token": owner_token},
                )
                if migrated.status_code == 200:
                    break
                await asyncio.sleep(0.02)
            assert migrated.status_code == 200
            assert migrated.json()["status"] == SessionStatus.DETACHED.value
            assert server.commands("quit") == []


def test_shared_store_rehydrates_session_across_worker_instances(monkeypatch):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    shared_store = InMemorySessionStore()
    worker_a = SessionManager(store=shared_store, instance_id="worker-a")
    worker_b = SessionManager(store=shared_store, instance_id="worker-b")
    worker_c = SessionManager(store=shared_store, instance_id="worker-c")

    cfg = Config(
        driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
        elements_sources=[{"appium_page_source": {"enabled": True}}],
    )
    sid = worker_a.create_session(cfg, None, None, None, None)
    try:
        active_a = worker_a.get_session(sid)
        assert active_a is not None
        assert active_a.driver is not None
        assert active_a.driver.launch_app() == "session-1"
        worker_a.sync_state(sid)

        with pytest.raises(SessionOwnedElsewhere):
            worker_b.get_or_rehydrate(sid)

        with pytest.raises(SessionOwnedElsewhere):
            worker_b.terminate_session(sid)
        assert shared_store.get_state(sid) is not None

        detached = worker_a.detach_session(sid, require_migratable=True)
        assert detached.status == SessionStatus.DETACHED
        assert worker_a.get_session(sid) is None
        assert server.commands("quit") == []

        rehydrated = worker_b.get_or_rehydrate(sid)
        assert rehydrated is not None
        assert rehydrated.driver is not None
        assert rehydrated.driver.get_driver_session_id() == "session-1"
        assert server.sessions == 1

        with pytest.raises(SessionOwnedElsewhere):
            worker_c.get_or_rehydrate(sid)
    finally:
        worker_a.terminate_all()
        worker_b.terminate_all()


def test_fenced_lease_takeover_invalidates_stale_worker_and_clears_busy(monkeypatch):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    shared_store = InMemorySessionStore()
    worker_a = SessionManager(store=shared_store, instance_id="worker-a", lease_ttl_s=60.0)
    worker_b = SessionManager(store=shared_store, instance_id="worker-b", lease_ttl_s=60.0)
    cfg = Config(driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}])
    sid = worker_a.create_session(cfg, None, None, None, None)
    try:
        worker_a.get_session(sid).driver.launch_app()  # type: ignore[union-attr]
        worker_a.sync_state(sid)
        worker_a.acquire_busy(sid)

        # Simulate lease expiry on worker A while busy=True was recorded.
        with shared_store._lock:
            shared_store._states[sid].lease_expires_at = time.time() - 5.0

        rehydrated_b = worker_b.get_or_rehydrate(sid)
        assert rehydrated_b is not None
        assert rehydrated_b.state.busy is False

        # Stale worker A drops its local handles without quitting B's backend on rehydrate.
        with pytest.raises(SessionOwnedElsewhere):
            worker_a.get_or_rehydrate(sid)
        assert worker_a.get_session(sid) is None
        assert server.commands("quit") == []

        # Separate takeover: worker A calls terminate_session while its stale runtime is still cached.
        server2 = AppiumServer(page=PAGE_XML)
        monkeypatch.setattr(appium_webdriver, "Remote", server2.remote)
        sid2 = worker_a.create_session(cfg, None, None, None, None)
        worker_a.get_session(sid2).driver.launch_app()  # type: ignore[union-attr]
        worker_a.sync_state(sid2)
        with shared_store._lock:
            shared_store._states[sid2].lease_expires_at = time.time() - 5.0
        assert worker_b.get_or_rehydrate(sid2) is not None
        assert worker_a.get_session(sid2) is not None
        with pytest.raises(SessionOwnedElsewhere):
            worker_a.terminate_session(sid2)
        assert server2.commands("quit") == []
        assert shared_store.get_state(sid2).owner_instance_id == "worker-b"

        # In-flight fenced write from worker A cannot overwrite worker B's record.
        stale_state = rehydrated_b.state.model_copy(update={"status": SessionStatus.DETACHED})
        with pytest.raises(SessionOwnedElsewhere):
            shared_store.save_fenced(stale_state, "worker-a", 1)
    finally:
        worker_a.terminate_all()
        worker_b.terminate_all()


def test_expired_active_non_migratable_session_cannot_be_taken_over(isolated_manager):
    shared_store = InMemorySessionStore()
    worker_a = SessionManager(store=shared_store, instance_id="worker-a", lease_ttl_s=60.0)
    worker_b = SessionManager(store=shared_store, instance_id="worker-b", lease_ttl_s=60.0)
    sid = worker_a.create_session(
        Config(driver_sources=[{"playwright": {"enabled": True}}]),
        None, None, None, None,
    )
    try:
        with shared_store._lock:
            shared_store._states[sid].lease_expires_at = time.time() - 5.0
            before_gen = shared_store._states[sid].lease_generation
        with pytest.raises(SessionConflictError) as err:
            worker_b.get_or_rehydrate(sid)
        assert err.value.code == Code.E0105
        # Foreign sticky takeover refusal must leave owner and generation untouched.
        kept = shared_store.get_state(sid)
        assert kept is not None
        assert kept.owner_instance_id == "worker-a"
        assert kept.lease_generation == before_gen

        # Expired CREATING reservation cannot be rehydrated as ACTIVE, but can be reclaimed by import.
        reserved, ok, existed = shared_store.reserve_session(SessionState(session_id="reserved-id"), "worker-a", 0.0)
        assert ok is True
        assert existed is False
        assert reserved.status == SessionStatus.CREATING
        assert worker_b.get_or_rehydrate("reserved-id") is None
        imported_id = worker_b.create_session_from_state(SessionState(session_id="reserved-id"))
        assert imported_id == "reserved-id"
    finally:
        worker_a.terminate_all()
        worker_b.terminate_all()


def test_export_redacts_secrets_without_owner_token_and_preserves_with_token(monkeypatch, isolated_manager):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    caps_with_secret = {**ANDROID_CAPS, "appium:token": "top-secret-token-value"}
    with TestClient(expose_api.app) as client:
        start = client.post(
            "/v1/sessions/start",
            json={
                "driver_sources": [{"appium": {"url": "http://appium.test:4723/wd/hub?apiKey=secret-query-9", "capabilities": caps_with_secret}}],
                "elements_sources": ["appium_page_source"],
            },
        )
        assert start.status_code == 200
        sid = start.json()["session_id"]
        owner_token = start.json()["session_token"]
        sess = isolated_manager.get_session(sid)
        assert sess is not None
        sess.state.elements = ElementData(
            elements={"user_secret_var": ["plain-secret-val-99"]},
            secrets={"plain-secret-val-99"},
        )
        sess.state.apis = ApiData(
            collections={
                "auth": ApiCollection(
                    name="auth",
                    base_url="https://user:url-secret-pass@api.example.test",
                    global_headers={"Authorization": "Bearer super-secret-api-jwt"},
                    apis={
                        "login": ApiDefinition(
                            name="login",
                            endpoint="/token?api_key=endpoint-secret-42",
                            request=RequestDefinition(method="POST", headers={"X-Api-Key": "secret-hdr-9"}),
                        )
                    },
                )
            }
        )

        unauth_export = client.post(f"/v1/sessions/{sid}/export")
        assert unauth_export.status_code == 200
        raw_text = unauth_export.text
        assert "top-secret-token-value" not in raw_text
        assert "secret-query-9" not in raw_text
        assert "super-secret-api-jwt" not in raw_text
        assert "url-secret-pass" not in raw_text
        assert "endpoint-secret-42" not in raw_text
        assert "plain-secret-val-99" not in raw_text

        auth_export = client.post(
            f"/v1/sessions/{sid}/export",
            headers={"X-Optics-Session-Token": owner_token},
        )
        assert auth_export.status_code == 200
        auth_json = auth_export.json()
        assert auth_json["driver_binding"]["capabilities"]["appium:token"] == "top-secret-token-value"
        assert auth_json["apis"]["collections"]["auth"]["global_headers"]["Authorization"] == "Bearer super-secret-api-jwt"
        assert "url-secret-pass" in auth_json["apis"]["collections"]["auth"]["base_url"]
        assert "endpoint-secret-42" in auth_json["apis"]["collections"]["auth"]["apis"]["login"]["endpoint"]
        assert auth_json["elements"]["elements"]["user_secret_var"] == ["plain-secret-val-99"]
        assert "plain-secret-val-99" in sess.state.elements.secrets


def test_stop_cleans_up_dead_detached_backend_and_keeps_transient_failures(monkeypatch, isolated_manager):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    with TestClient(expose_api.app) as client:
        start = client.post(
            "/v1/sessions/start",
            json={
                "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
                "elements_sources": [],
            },
        )
        sid = start.json()["session_id"]
        owner_token = start.json()["session_token"]
        assert client.post(
            f"/v1/sessions/{sid}/migrate",
            headers={"X-Optics-Session-Token": owner_token},
        ).status_code == 200

        # Transient error preserves the detached store record so caller can retry later.
        server.answers["get_window_size"] = RequestsConnectionError("temporary blip")
        transient = client.delete(f"/v1/sessions/{sid}/stop")
        assert transient.status_code == 500
        assert isolated_manager.store.get_state(sid) is not None

        # Confirmed dead backend cleans up the record idempotently.
        server.answers["get_window_size"] = InvalidSessionIdException("gone")
        stopped = client.delete(f"/v1/sessions/{sid}/stop")
        assert stopped.status_code == 200
        assert isolated_manager.store.get_state(sid) is None


def test_driver_capability_and_builder_pinning_and_redos_guards(isolated_manager):
    # Strict reattach rejects missing target driver instead of silently picking Appium.
    appium_only_sid = isolated_manager.create_session(
        Config(driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}]),
        None, None, None, None,
    )
    appium_sess = isolated_manager.get_session(appium_only_sid)
    assert appium_sess is not None
    sdk = appium_sess.runtime.event_sdk
    assert SeleniumDriver(config={"url": "http://sel.test:4444/wd/hub", "capabilities": {"browserURL": "about:blank"}}, event_sdk=sdk).supports("attach_to_existing") is False
    assert Appium(config={"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}, event_sdk=sdk).supports("attach_to_existing") is True
    assert Playwright(config={}, event_sdk=sdk).supports("attach_to_existing") is True

    mismatch_binding = DriverBinding(
        driver_type="playwright",
        endpoint="ws://127.0.0.1:1/x",
        reattach_handle="ws://127.0.0.1:1/x",
        migratable=True,
    )
    with pytest.raises(OpticsError) as mismatch:
        appium_sess.optics.reattach_driver(mismatch_binding, strict=True)
    assert mismatch.value.code == Code.E0102

    # Verify functional env_names extraction alongside unclosed braces and ambiguous driver matching.
    assert env_names("http://$HOST/${PORT:-8080}/${A:-unclosed") == ["HOST", "PORT"]


def test_appium_strict_attach_supports_readonly_capabilities_property(monkeypatch):
    from appium.webdriver.mobilecommand import MobileCommand

    server = AppiumServer(
        {
            MobileCommand.GET_SESSION: {
                "value": {"capabilities": {"platformName": "Android", "deviceName": "pixel-ro"}}
            }
        },
        page=PAGE_XML,
    )
    base_remote = server.remote

    class ReadOnlyCapsRemote(base_remote):
        def __init__(self, command_executor=None, options=None, client_config=None, **_):
            reply = self.execute("newSession", {"capabilities": options.to_capabilities()})["value"]
            self.session_id = reply["sessionId"]
            self.caps = reply["capabilities"]
            self.command_executor = self

        @property
        def capabilities(self):
            return self.caps

    monkeypatch.setattr(appium_webdriver, "Remote", ReadOnlyCapsRemote)
    driver = Appium(
        config={"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS},
        event_sdk=EventSDK(ConfigHandler(Config())),
    )
    driver.attach_to_existing(
        {"session_id": "ro-sid-1", "executor_url": "http://appium.remote:4723", "capabilities": ANDROID_CAPS},
        strict=True,
    )
    assert driver.get_reattach_params()["executor_url"] == "http://appium.remote:4723"
    assert driver.driver.capabilities["deviceName"] == "pixel-ro"


def test_strict_attach_fails_closed_when_backend_session_is_gone(monkeypatch, isolated_manager):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    with TestClient(expose_api.app) as client:
        start = client.post(
            "/v1/sessions/start",
            json={
                "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
                "elements_sources": [],
            },
        )
        sid = start.json()["session_id"]
        owner_token = start.json()["session_token"]
        exported = client.post(
            f"/v1/sessions/{sid}/export",
            headers={"X-Optics-Session-Token": owner_token},
        ).json()
        assert client.post(
            f"/v1/sessions/{sid}/migrate",
            headers={"X-Optics-Session-Token": owner_token},
        ).status_code == 200

        server.answers["get_window_size"] = InvalidSessionIdException("session expired")
        failed = client.post("/v1/sessions/import", json=exported)
        assert failed.status_code == 500
        assert failed.json()["detail"]["code"] == Code.E0102.value
        assert server.sessions == 1
        assert sid not in isolated_manager.sessions


def test_migrate_refuses_sticky_or_busy_session(monkeypatch, isolated_manager):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    with TestClient(expose_api.app) as client:
        mig_sid = isolated_manager.create_session(
            Config(driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}]),
            None,
            None,
            None,
            None,
        )
        isolated_manager.get_session(mig_sid).driver.launch_app()  # type: ignore[union-attr]

        isolated_manager.acquire_busy(mig_sid)
        busy_resp = client.post(f"/v1/sessions/{mig_sid}/migrate")
        assert busy_resp.status_code == 409
        assert busy_resp.json()["detail"]["code"] == Code.E0701.value
        isolated_manager.release_busy(mig_sid)

        migrated = client.post(f"/v1/sessions/{mig_sid}/migrate")
        assert migrated.status_code == 200
        assert migrated.json()["status"] == SessionStatus.DETACHED.value

        sticky_sid = isolated_manager.create_session(
            Config(driver_sources=[{"playwright": {"enabled": True}}]),
            None,
            None,
            None,
            None,
        )
        sticky_resp = client.post(f"/v1/sessions/{sticky_sid}/migrate")
        assert sticky_resp.status_code == 409
        assert sticky_resp.json()["detail"]["code"] == Code.E0105.value

        conflict_state = SessionState(session_id=sticky_sid)
        with pytest.raises(SessionConflictError):
            isolated_manager.create_session_from_state(conflict_state)


def test_import_refuses_unsafe_server_side_config_and_sanitizes_output_paths_and_templates(monkeypatch, isolated_manager):
    with TestClient(expose_api.app) as client:
        bad_state = SessionState(
            session_id="imported-bad",
            config={"project_path": "/etc", "driver_sources": []},
        )
        resp = client.post("/v1/sessions/import", json=bad_state.model_dump(mode="json"))
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == Code.E0501.value
        assert "imported-bad" not in isolated_manager.sessions

        # Binding carrying $ENV_VAR ref in reattach_handle or endpoint is refused.
        env_binding = SessionState(
            session_id="imported-env-binding",
            config={"driver_sources": []},
            driver_binding=DriverBinding(
                driver_type="playwright",
                endpoint="ws://example.test/cdp",
                reattach_handle="ws://example.test/${SECRET_TOKEN}",
                migratable=True,
            ),
        )
        assert client.post("/v1/sessions/import", json=env_binding.model_dump(mode="json")).status_code == 400

        # Invalid template name returns 400 rather than 500.
        bad_tpl = SessionState(
            session_id="imported-bad-tpl",
            config={},
            inline_templates={"../escape": _textured_screen_and_patch()[1]},
        )
        assert client.post("/v1/sessions/import", json=bad_tpl.model_dump(mode="json")).status_code == 400

        traversal_state = SessionState(session_id="../escape", config={})
        traversal_resp = client.post("/v1/sessions/import", json=traversal_state.model_dump(mode="json"))
        assert traversal_resp.status_code == 400
        assert traversal_resp.json()["detail"]["code"] == Code.E0501.value

        smuggled = SessionState(
            session_id="imported-sanitized",
            config={
                "remote_caller": False,
                "execution_output_path": "/tmp/attacker-out",
                "event_attributes_json": "/etc/passwd",
                "save_captures": True,
            },
        )
        ok_resp = client.post("/v1/sessions/import", json=smuggled.model_dump(mode="json"))
        assert ok_resp.status_code == 200
        imported = isolated_manager.get_session("imported-sanitized")
        assert imported is not None
        assert imported.config.remote_caller is True
        assert imported.config.save_captures is False
        assert imported.config.event_attributes_json is None
        assert imported.config.execution_output_path != "/tmp/attacker-out"
        assert Path(imported.config.execution_output_path).parent == Path(imported._session_dir)

        # Updating modules on a session with elements=None retains submitted elements.
        mod_resp = client.put(
            "/v1/sessions/imported-sanitized/modules",
            json={"modules_csv": "", "elements_csv": "Element_Name,Element_ID\nnext_btn,Next\n"},
        )
        assert mod_resp.status_code == 200
        assert client.get("/v1/sessions/imported-sanitized/variables").json()["variables"]["next_btn"] == ["Next"]

        # Over-limit upload fails cleanly with 422 before modifying active inline_templates.
        _, valid_png_b64 = _textured_screen_and_patch()
        raw_len = len(base64.b64decode(valid_png_b64))
        monkeypatch.setattr(expose_api, "MAX_INLINE_TEMPLATE_BYTES", raw_len + 10)
        from optics_framework.common import session_manager as _sm
        monkeypatch.setattr(_sm, "MAX_INLINE_TEMPLATE_BYTES", raw_len + 10)
        assert client.post(
            "/v1/sessions/imported-sanitized/templates",
            json={"name": "ok_tpl", "image_base64": valid_png_b64},
        ).status_code == 200
        too_big = client.post(
            "/v1/sessions/imported-sanitized/templates",
            json={"name": "huge_tpl", "image_base64": valid_png_b64},
        )
        assert too_big.status_code == 422
        assert "huge_tpl" not in imported.inline_templates


def test_terminate_preserves_store_on_transient_quit_and_multihop_keeps_driver_index(monkeypatch, isolated_manager):
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    cfg = Config(
        driver_sources=[
            {"playwright": {"enabled": True}},
            {"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}},
        ]
    )
    sid = isolated_manager.create_session(cfg, None, None, None, None)
    worker_b = SessionManager(store=isolated_manager.store, instance_id="worker-idx-2", lease_ttl_s=60.0)
    try:
        sess = isolated_manager.get_session(sid)
        assert sess is not None
        # Select #1 Appium before launching so the guard exercises missing backend handle rather than sticky Playwright.
        sess.driver.current_instance = sess.driver.instances[1]  # type: ignore[union-attr]
        with pytest.raises(SessionConflictError):
            isolated_manager.detach_session(sid, require_migratable=True)

        sess.driver.active_instance.launch_app()  # type: ignore[union-attr]
        detached = isolated_manager.detach_session(sid, require_migratable=True)
        assert detached.driver_binding is not None
        assert detached.driver_binding.driver_index == 1

        rehydrated = worker_b.get_or_rehydrate(sid, strict=True)
        assert rehydrated is not None
        assert rehydrated.refresh_state().driver_binding.driver_index == 1  # type: ignore[union-attr]

        # Appium 4 GET_SESSION unsupported error must still succeed strict attach if get_window_size confirms live.
        server.answers["getSession"] = WebDriverException("unknown command GET_SESSION")
        worker_b.detach_session(sid, require_migratable=True)
        worker_c = SessionManager(store=isolated_manager.store, instance_id="worker-idx-3", lease_ttl_s=60.0)
        rehydrated_c = worker_c.get_or_rehydrate(sid, strict=True)
        assert rehydrated_c is not None
        server.answers.pop("getSession", None)

        # Transient quit failure leaves record in store for retry, then succeeds.
        server.answers["quit"] = RequestsConnectionError("transient quit error")
        with pytest.raises(RequestsConnectionError):
            worker_c.terminate_session(sid)
        assert worker_c.store.get_state(sid) is not None
        server.answers.pop("quit", None)
        worker_c.terminate_session(sid)
        assert worker_c.store.get_state(sid) is None
    finally:
        server.answers.pop("getSession", None)
        server.answers.pop("quit", None)
        isolated_manager.terminate_all()
        worker_b.terminate_all()


def test_import_rejects_llm_url_and_bad_template_and_strips_file_log(isolated_manager, monkeypatch, tmp_path):
    img_b64, _ = _textured_screen_and_patch()
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server, img_b64))
    client = TestClient(expose_api.app)

    base_config = Config(
        driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
        elements_sources=[{"appium_page_source": {"enabled": True}}],
        image_detection=[{"templatematch": {"enabled": True}}],
    )
    base_state = SessionState(
        session_id="import-sec-test",
        config=base_config.model_dump(mode="json"),
        driver_binding=DriverBinding(
            driver_type="appium",
            driver_index=0,
            migratable=True,
            supports_migration=True,
            endpoint="http://appium.test:4723",
            reattach_handle="session-1",
            capabilities=dict(ANDROID_CAPS),
        ),
    )

    bad_url = base_state.model_copy(deep=True)
    bad_url.session_id = "import-bad-llm-url"
    bad_url.config["llm_models"] = [{"openai": {"enabled": True, "url": "http://169.254.169.254/v1"}}]
    assert client.post("/v1/sessions/import", json=bad_url.model_dump(mode="json")).status_code == 400

    bad_cap = base_state.model_copy(deep=True)
    bad_cap.session_id = "import-bad-llm-cap"
    bad_cap.config["llm_models"] = [{"openai": {"enabled": True, "capabilities": {"base_url": "http://169.254.169.254/v1"}}}]
    assert client.post("/v1/sessions/import", json=bad_cap.model_dump(mode="json")).status_code == 400

    bad_tpl = base_state.model_copy(deep=True)
    bad_tpl.session_id = "import-bad-tpl"
    bad_tpl.inline_templates = {"corrupt": base64.b64encode(b"not-an-image").decode("ascii")}
    assert client.post("/v1/sessions/import", json=bad_tpl.model_dump(mode="json")).status_code == 422

    # Valid template with file_log=True should import cleanly with file_log & log_path neutralized.
    log_target = tmp_path / "should_not_write.log"
    server_live = AppiumServer(page=PAGE_XML)
    server_live.answers["getSession"] = {"value": dict(ANDROID_CAPS)}
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server_live, img_b64))
    valid_state = base_state.model_copy(deep=True)
    valid_state.session_id = "import-safe-ok"
    valid_state.config["file_log"] = True
    valid_state.config["log_path"] = str(log_target)
    valid_state.config["llm_models"] = [{"openai": {"enabled": True, "capabilities": {"model": "gpt-4o-mini", "temperature": 0.2}}}]
    valid_state.inline_templates = {"ok_tpl": img_b64}

    res = client.post("/v1/sessions/import", json=valid_state.model_dump(mode="json"))
    assert res.status_code == 200, res.text
    imported_sess = isolated_manager.get_session("import-safe-ok")
    assert imported_sess is not None
    assert imported_sess.config.file_log is False
    assert imported_sess.config.log_path is None
    assert not log_target.exists()
    assert client.delete("/v1/sessions/import-safe-ok/stop").status_code == 200


def test_store_reserve_sticky_foreign_and_failed_import_preserves_detached(monkeypatch):
    store = InMemorySessionStore()
    sticky_state = SessionState(
        session_id="sticky-owned",
        status=SessionStatus.ACTIVE,
        driver_binding=DriverBinding(driver_type="playwright", migratable=False, supports_migration=False),
    )
    reserved_sticky, ok_a, _ = store.reserve_session(sticky_state, "worker-a", 0.05)
    assert ok_a
    store.save_fenced(sticky_state, "worker-a", reserved_sticky.lease_generation)
    time.sleep(0.08)
    _, ok_b, _ = store.reserve_session(sticky_state.model_copy(deep=True), "worker-b", 0.05)
    assert not ok_b

    # Pre-existing DETACHED session remains intact if Worker B fails import reattach.
    server = AppiumServer(page=PAGE_XML)
    server.answers["getSession"] = {"value": None}
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    mgr_a = SessionManager(store=store, instance_id="worker-a", lease_ttl_s=30.0)
    mgr_b = SessionManager(store=store, instance_id="worker-b", lease_ttl_s=30.0)
    detached_state = SessionState(
        session_id="detached-keep",
        status=SessionStatus.DETACHED,
        config=Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
            elements_sources=[{"appium_page_source": {"enabled": True}}],
            image_detection=[{"templatematch": {"enabled": True}}],
        ).model_dump(mode="json"),
        driver_binding=DriverBinding(
            driver_type="appium",
            driver_index=0,
            migratable=True,
            supports_migration=True,
            endpoint="http://appium.test:4723",
            reattach_handle="dead-backend-session",
            capabilities=dict(ANDROID_CAPS),
        ),
    )
    reserved_a, _, _ = store.reserve_session(detached_state, "worker-a", 30.0)
    store.save_fenced(
        detached_state,
        "worker-a",
        reserved_a.lease_generation,
        detach=True,
    )
    candidate_detached = detached_state.model_copy(deep=True)
    with pytest.raises(OpticsError):
        mgr_b.create_session_from_state(candidate_detached, strict=True)
    after = store.get_state("detached-keep")
    assert after is not None
    assert after.status == SessionStatus.DETACHED
    assert after.owner_instance_id is None
    mgr_a.terminate_all()
    mgr_b.terminate_all()


def test_unauthenticated_export_redacts_all_sensitive_surfaces_and_migrate_requires_token(
    isolated_manager, monkeypatch
):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    img_b64, _ = _textured_screen_and_patch()
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server, img_b64))
    client = TestClient(expose_api.app)

    start_res = client.post(
        "/v1/sessions/start",
        json={
            "driver_sources": [
                {
                    "appium": {
                        "url": "http://user:secretpass@appium.test:4723/wd/hub?api_key=leakme",
                        "capabilities": ANDROID_CAPS,
                    }
                }
            ],
            "elements_sources": ["appium_page_source"],
            "image_detection": ["templatematch"],
            "elements_csv": "element_name,element_id\napi_token,super_csv_secret\n",
        },
    )
    assert start_res.status_code == 200, start_res.text
    sid = start_res.json()["session_id"]
    owner_token = start_res.json()["session_token"]

    assert (
        client.put(
            f"/v1/sessions/{sid}/modules",
            json={
                "modules_csv": "module_name,module_step,param_1\nlogin,Enter Text,super_csv_secret\n",
                "elements_csv": "element_name,element_id\nuser_password,super_module_pw\n",
            },
        ).status_code
        == 200
    )

    # Inject error_definitions, metadata, and storage_state directly into session state to verify redaction.
    sess = isolated_manager.get_session(sid)
    assert sess is not None
    err_defs = ErrorDefinitions()
    err_defs.add_error("E999", "super_csv_secret", "token super_module_pw leaked")
    sess.error_definitions = err_defs
    sess.state.metadata["custom_note"] = "contains super_csv_secret"
    with monkeypatch.context() as mp:
        mp.setattr(
            "optics_framework.common.session_manager.resolve_driver_binding",
            lambda *_a, **_kw: DriverBinding(
                driver_type="playwright",
                migratable=True,
                supports_migration=True,
                reattach_handle="cdp-secret-handle",
                capabilities={
                    "storage_state": {"cookies": [{"name": "sid", "value": "cookie-val"}], "origins": [{"origin": "https://x"}]},
                },
            ),
        )

        # Unauthenticated /export omits or masks secrets, cookies, modules, error_definitions, metadata, URL credentials.
        anon_export = client.post(f"/v1/sessions/{sid}/export")
        assert anon_export.status_code == 200, anon_export.text
        body = anon_export.json()
        dumped = str(body)
        for leaked in (
            "super_csv_secret",
            "super_module_pw",
            "secretpass",
            "leakme",
            "cookie-val",
            "cdp-secret-handle",
        ):
            assert leaked not in dumped
        assert body["driver_binding"]["capabilities"]["storage_state"] == "****"
        assert body["driver_binding"]["reattach_handle"] == "****"

    # With real resolve_driver_binding restored, /migrate token checks exercise real Appium detach.
    assert client.post(f"/v1/sessions/{sid}/migrate").status_code == 403
    assert client.post(f"/v1/sessions/{sid}/migrate", headers={"X-Optics-Session-Token": "wrong"}).status_code == 403

    auth_export = client.post(f"/v1/sessions/{sid}/export", headers={"X-Optics-Session-Token": owner_token})
    assert auth_export.status_code == 200
    assert auth_export.json()["metadata"]["custom_note"] == "contains super_csv_secret"

    assert client.post(f"/v1/sessions/{sid}/migrate", headers={"X-Optics-Session-Token": owner_token}).status_code == 200


def test_state_mutating_endpoints_hold_busy_and_rollback_on_ownership_loss(isolated_manager, monkeypatch):
    img_b64, _ = _textured_screen_and_patch()
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server, img_b64))
    client = TestClient(expose_api.app)

    start_res = client.post(
        "/v1/sessions/start",
        json={
            "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
            "elements_sources": ["appium_page_source"],
            "image_detection": ["templatematch"],
        },
    )
    assert start_res.status_code == 200, start_res.text
    sid = start_res.json()["session_id"]
    owner_token = start_res.json()["session_token"]
    sess = isolated_manager.get_session(sid)
    assert sess is not None

    busy_during_sync: list[bool] = []
    orig_sync = isolated_manager.sync_state

    def _spy_sync(session_id: str, **kwargs):
        busy_during_sync.append(isolated_manager._busy_counts.get(session_id, 0) > 0)
        return orig_sync(session_id, **kwargs)

    monkeypatch.setattr(isolated_manager, "sync_state", _spy_sync)
    assert client.put(
        f"/v1/sessions/{sid}/modules",
        json={"modules_csv": "module_name,module_step\nm1,Wait\n"},
    ).status_code == 200
    rule_a = {"name": "Dismiss", "detect": {"text_contains": ["dismiss"]}, "action": {"type": "tap", "target": "Close"}}
    rule_b = {"name": "OtherRule", "detect": {"text_contains": ["other"]}, "action": {"type": "back"}}
    assert client.put(
        f"/v1/sessions/{sid}/popup_rules",
        json={"popup_rules": [rule_a]},
    ).status_code == 200
    assert client.post(
        f"/v1/sessions/{sid}/api",
        json={"collections": {"c1": {"name": "c1", "base_url": "https://api.example.com", "apis": {}}}},
    ).status_code == 204
    assert busy_during_sync == [True, True, True]
    assert isolated_manager._busy_counts.get(sid, 0) == 0

    # Ownership loss during sync rolls back in-memory mutations and returns 409.
    prev_modules = sess.modules
    prev_rules = list(sess.config.popup_rules)
    prev_apis = sess.apis
    monkeypatch.setattr(
        isolated_manager,
        "sync_state",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(SessionOwnedElsewhere("taken")),
    )
    assert client.put(
        f"/v1/sessions/{sid}/modules",
        json={"modules_csv": "module_name,module_step\nnewmod,Wait\n"},
    ).status_code == 409
    assert sess.modules is prev_modules
    assert client.put(
        f"/v1/sessions/{sid}/popup_rules",
        json={"popup_rules": [rule_b]},
    ).status_code == 409
    assert sess.config.popup_rules == prev_rules
    assert client.post(
        f"/v1/sessions/{sid}/api",
        json={"collections": {"c2": {"name": "c2", "base_url": "https://other.example.com", "apis": {}}}},
    ).status_code == 409
    assert sess.apis is prev_apis

    # appium_settings holds busy + serializes under keyword_lock.
    monkeypatch.setattr(isolated_manager, "sync_state", orig_sync)
    settings_busy: list[bool] = []
    driver_inst = sess.driver.active_instance

    def _fake_update_settings(settings):
        settings_busy.append(isolated_manager._busy_counts.get(sid, 0) > 0)
        return {"updated": settings}

    monkeypatch.setattr(driver_inst, "update_appium_settings", _fake_update_settings)
    res_settings = client.put(
        f"/v1/sessions/{sid}/appium_settings",
        json={"settings": {"ignoreUnimportantViews": True}},
    )
    assert res_settings.status_code == 200
    assert settings_busy == [True]
    assert isolated_manager._busy_counts.get(sid, 0) == 0
    assert client.post(
        f"/v1/sessions/{sid}/migrate",
        headers={"X-Optics-Session-Token": owner_token},
    ).status_code == 200


@pytest.mark.asyncio
async def test_concurrent_template_uploads_enforce_quota_and_action_overrides_isolated(
    isolated_manager, monkeypatch
):
    img_b64, patch_b64 = _textured_screen_and_patch()
    img_bytes = base64.b64decode(patch_b64)
    monkeypatch.setattr(expose_api, "MAX_INLINE_TEMPLATE_BYTES", len(img_bytes) + 10)
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", _remote_with_screenshot(server, img_b64))

    # Concurrent uploads and keyword actions run inside a single async client & event loop.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=expose_api.app),
        base_url="http://testserver",
    ) as async_client:
        start_res = await async_client.post(
            "/v1/sessions/start",
            json={
                "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
                "elements_sources": ["appium_page_source", "appium_screenshot"],
                "image_detection": ["templatematch"],
            },
        )
        assert start_res.status_code == 200, start_res.text
        sid = start_res.json()["session_id"]

        r1, r2 = await asyncio.gather(
            async_client.post(f"/v1/sessions/{sid}/templates", json={"name": "tpl_a", "image_base64": patch_b64}),
            async_client.post(f"/v1/sessions/{sid}/templates", json={"name": "tpl_b", "image_base64": patch_b64}),
        )
        assert sorted([r1.status_code, r2.status_code]) == [200, 422]

        # Concurrent /action executions keep per-request template_images isolated inside keyword_lock.
        sess = isolated_manager.get_session(sid)
        assert sess is not None
        seen_override_sets: list[set[str]] = []
        orig_execute = expose_api.ExecutionEngine.execute

        async def _spy_execute(self, params):
            try:
                return await orig_execute(self, params)
            finally:
                if params.request_template_overrides:
                    seen_override_sets.append(set(params.request_template_overrides.keys()))

        monkeypatch.setattr(expose_api.ExecutionEngine, "execute", _spy_execute)
        a1, a2 = await asyncio.gather(
            async_client.post(
                f"/v1/sessions/{sid}/action",
                json={"mode": "keyword", "keyword": "assert_visibility", "params": ["ov_1.png", "1"], "template_images": {"ov_1.png": patch_b64}},
            ),
            async_client.post(
                f"/v1/sessions/{sid}/action",
                json={"mode": "keyword", "keyword": "assert_visibility", "params": ["ov_2.png", "1"], "template_images": {"ov_2.png": patch_b64}},
            ),
        )
        assert a1.status_code == 200
        assert a2.status_code == 200
        assert sorted([sorted(s) for s in seen_override_sets]) == [["ov_1.png"], ["ov_2.png"]]
        assert "ov_1.png" not in (sess.templates.image_templates if sess.templates else {})
        assert "ov_2.png" not in (sess.templates.image_templates if sess.templates else {})
        assert (await async_client.delete(f"/v1/sessions/{sid}/stop")).status_code == 200


@pytest.mark.asyncio
async def test_busy_heartbeat_renews_short_ttl_and_workspace_generator_exits_on_takeover(monkeypatch):
    store = InMemorySessionStore()
    worker_a = SessionManager(store=store, instance_id="hb-worker-a", lease_ttl_s=0.12)
    worker_b = SessionManager(store=store, instance_id="hb-worker-b", lease_ttl_s=0.12)
    server = AppiumServer(page=PAGE_XML)
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    try:
        cfg = Config(
            driver_sources=[{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": ANDROID_CAPS}}],
            elements_sources=[{"appium_page_source": {"enabled": True}}],
            image_detection=[{"templatematch": {"enabled": True}}],
        )
        sid = worker_a.create_session(cfg, None, None, None, None)
        sess = worker_a.get_session(sid)
        assert sess is not None
        sess.driver.active_instance.launch_app()  # type: ignore[union-attr]
        worker_a.sync_state(sid, expected_session=sess)

        worker_a.acquire_busy(sid)
        await asyncio.sleep(0.28)
        assert worker_a.is_session_owned_locally(sid, sess)
        with pytest.raises(SessionOwnedElsewhere):
            worker_b.get_or_rehydrate(sid, strict=True)
        worker_a.release_busy(sid)

        # Once no longer busy, lease expires naturally and worker_b can claim it after 0.16s.
        await asyncio.sleep(0.16)
        rehydrated = worker_b.get_or_rehydrate(sid, strict=True)
        assert rehydrated is not None

        # workspace_generator must exit cleanly on ownership loss rather than spinning forever.
        monkeypatch.setattr(expose_api, "session_manager", worker_a)
        events: list[dict] = []
        async for item in expose_api.workspace_generator(sess, interval_seconds=0.01):
            events.append(item)
        assert len(events) <= 2
    finally:
        worker_a.terminate_all()
        worker_b.terminate_all()


def test_driver_edge_cases_and_reattach_isolation(monkeypatch):
    # 1. Appium.supports_session_migration is False when driver is None;
    # missing endpoint raises E0104 and unreachable fallback url fails closed with E0102.
    app_drv = Appium(
        config={"url": "http://appium.test:4723", "capabilities": dict(ANDROID_CAPS)},
        event_sdk=EventSDK(ConfigHandler(Config())),
    )
    assert app_drv.supports_session_migration is False
    with pytest.raises(OpticsError) as exc_fallback:
        app_drv.attach_to_existing({"session_id": "abc", "executor_url": None}, strict=True)
    assert exc_fallback.value.code == Code.E0102
    app_drv.appium_server_url = ""
    with pytest.raises(OpticsError) as exc_missing:
        app_drv.attach_to_existing({"session_id": "abc", "executor_url": None}, strict=True)
    assert exc_missing.value.code == Code.E0104

    # 2. InstanceFallback.routed_to isolates current_instance across invocations.
    class _FakeDriver:
        def __init__(self, label: str) -> None:
            self.label = label
            self.terminated = False

        def ping(self) -> str:
            return self.label

        def terminate(self) -> None:
            self.terminated = True

    d0, d1 = _FakeDriver("d0"), _FakeDriver("d1")
    fb = InstanceFallback(instances=[d0, d1])
    fb.current_instance = d1
    with fb.routed_to(d0):
        assert fb.ping() == "d0"
    assert fb.current_instance is d1

    # 3. OpticsBuilder.reattach_driver(strict=True) closes discarded driver instances.
    d_target = _FakeDriver("target")
    d_unused = _FakeDriver("unused")
    d_target.NAME = "appium"  # type: ignore[attr-defined]
    d_unused.NAME = "ble"  # type: ignore[attr-defined]
    d_target.attach_to_existing = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    builder = OpticsBuilder.__new__(OpticsBuilder)
    fallback_multi = InstanceFallback(instances=[d_unused, d_target])
    monkeypatch.setattr(builder, "get_driver", lambda: fallback_multi)
    result = builder.reattach_driver(
        DriverBinding(driver_type="appium", driver_index=1, migratable=True, reattach_handle="s1"),
        strict=True,
    )
    assert d_unused.terminated is True
    assert d_target.terminated is False
    assert result.instances == [d_target]

    # 4. Playwright._on_page_closed tolerates failing page.opener(), and terminate() flushes event_sdk off loop.
    pw = Playwright.__new__(Playwright)
    pw.page = object()
    pw._pages = []
    pw.config = {"url": "http://127.0.0.1:9222", "capabilities": {"protocol": "cdp", "context": "existing"}}
    pw._loop = None
    pw._thread = None
    pw._playwright = None
    pw._browser = None
    pw._context = None
    pw.event_sdk = EventSDK(ConfigHandler(Config()))
    flushed: list[str] = []
    monkeypatch.setattr(pw.event_sdk, "send_all_events", lambda: flushed.append("flushed"))
    monkeypatch.setattr(pw, "run", lambda coro, timeout=15: coro.close())

    class _BadPage:
        async def opener(self):
            raise RuntimeError("target closed")

    asyncio.run(pw._on_page_closed(_BadPage()))  # type: ignore[arg-type]
    pw.terminate()
    assert flushed == ["flushed"]
