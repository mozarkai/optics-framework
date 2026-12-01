"""End-to-end journey tests for stateless session state, leasing, and cross-server migration (#351)."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock
import zlib

from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError
import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config, ConfigHandler, env_names, expand_env
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.models import DriverBinding, SessionState, SessionStatus
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.session_store import (
    ENV_SESSION_STORE,
    InMemorySessionStore,
    SQLiteSessionStore,
    SessionOwnedElsewhere,
    _sqlite_path_from_uri,
    create_session_store,
)
from optics_framework.engines.drivers import ble as ble_mod, playwright as pw_mod
from optics_framework.engines.drivers.selenium import SeleniumDriver
from optics_framework.helper import mcp_server, serve
from tests.units.fake_appium import AppiumServer

_APPIUM_URL = "http://localhost:4723"
_SERVER_A = "server-a"
_SERVER_B = "server-b"
_SECRET_VALUE = "super-secret-token"
_PAGE_XML = '<hierarchy><android.widget.TextView text="Hello Migration" /></hierarchy>'


def _png_bytes(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (12, 34, 56)) -> bytes:
    """Build a valid minimal RGB PNG using stdlib zlib/struct only."""
    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _appium_start_payload(**extra) -> dict:
    payload = {
        "driver_sources": [
            {
                "appium": {
                    "enabled": True,
                    "url": _APPIUM_URL,
                    "capabilities": {
                        "platformName": "Android",
                        "automationName": "UiAutomator2",
                        "deviceName": "emulator-5554",
                        "udid": "emulator-5554",
                    },
                }
            }
        ],
        "elements_sources": ["appium_find_element", "appium_page_source"],
    }
    payload.update(extra)
    return payload


def _start_appium_session(client: TestClient, **extra) -> tuple[str, dict]:
    res = client.post("/v1/sessions/start", json=_appium_start_payload(**extra))
    assert res.status_code == 200, res.text
    body = res.json()
    return body["session_id"], body


class _StickyDriver:
    NAME = "sticky"
    supports_session_migration = False

    def __init__(self) -> None:
        self.terminated = False

    def can_migrate_session(self) -> bool:
        return False

    def terminate(self) -> None:
        self.terminated = True

    def detach(self) -> None:
        self.terminate()

    def get_driver_session_id(self) -> str:
        return "sticky-1"


def _make_fake_playwright(
    *,
    urls: list[str] | None = None,
    has_context: bool = True,
):
    """Build a stub async_playwright factory simulating remote CDP tabs and disconnect behavior."""
    state = {"browser_closed": False, "pw_stopped": False, "brought_to_front": []}
    tab_urls = urls if urls is not None else ["https://app.example.test/dashboard"]

    class FakePage:
        def __init__(self, url: str) -> None:
            self.url = url
            self.closed = False

        def is_closed(self) -> bool:
            return self.closed

        def on(self, _event: str, _handler) -> None:
            return None

        async def bring_to_front(self) -> None:
            state["brought_to_front"].append(self.url)

    class FakeContext:
        def __init__(self) -> None:
            self.pages = [FakePage(u) for u in tab_urls]

        def set_default_timeout(self, _ms: int) -> None:
            return None

        def on(self, _event: str, _handler) -> None:
            return None

    context = FakeContext()

    class FakeBrowser:
        def __init__(self) -> None:
            self.contexts = [context] if has_context else []

        async def close(self) -> None:
            state["browser_closed"] = True

    class FakeBrowserType:
        async def connect_over_cdp(self, _url: str, headers=None, timeout=None) -> FakeBrowser:
            assert headers == {"Authorization": "Bearer tok"}
            assert timeout is not None
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeBrowserType()

        async def stop(self) -> None:
            state["pw_stopped"] = True

    class FakeStarter:
        async def start(self) -> FakePlaywright:
            return FakePlaywright()

    return (lambda: FakeStarter()), context, state


def test_appium_session_migrates_end_to_end_across_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2", "udid": "emulator-5554"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    db_file = tmp_path / "shared_sessions.db"
    store_a = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    store_b = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    mgr_a = SessionManager(store=store_a, instance_id=_SERVER_A, lease_ttl_s=60.0)
    mgr_b = SessionManager(store=store_b, instance_id=_SERVER_B, lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_a)
    png_raw = _png_bytes(3, 3, (1, 2, 3))

    try:
        with TestClient(expose_api.app) as client:
            sid, start_body = _start_appium_session(
                client,
                api_data={"global_defaults": {"base_url": "https://api.example.com"}, "collections": {}},
            )
            assert start_body["instance_id"] == _SERVER_A
            assert start_body["migratable"] is True

            tpl_res = client.post(
                f"/v1/sessions/{sid}/templates",
                json={"name": "login_btn", "image_base64": base64.b64encode(png_raw).decode("ascii")},
            )
            assert tpl_res.status_code == 200, tpl_res.text

            sess_a = mgr_a.get_local_session(sid)
            assert sess_a is not None
            sess_a.elements.elements["auth_token"] = [_SECRET_VALUE]
            sess_a.elements.secrets.add(_SECRET_VALUE)
            sess_a.state.metadata["workspace_hash"] = "ws-hash-123"
            mgr_a.sync_state(sid)

            mod_res = client.put(
                f"/v1/sessions/{sid}/modules",
                json={
                    "modules_csv": "module_name,module_step,param_1\nDismiss,Press Element,${close_btn}\n",
                    "elements_csv": "Element_Name,Element_ID\nclose_btn,//Button[@text='OK']\n",
                },
            )
            assert mod_res.status_code == 200, mod_res.text

            pop_res = client.put(
                f"/v1/sessions/{sid}/popup_rules",
                json={
                    "popup_rules": [
                        {
                            "name": "Allow",
                            "detect": {"text_contains": ["Allow"]},
                            "action": {"type": "module", "target": "Dismiss"},
                        }
                    ]
                },
            )
            assert pop_res.status_code == 200, pop_res.text

            mig_res = client.post(f"/v1/sessions/{sid}/migrate")
            assert mig_res.status_code == 200, mig_res.text
            mig_body = mig_res.json()
            assert mig_body["status"] == "detached"
            assert mig_body["migratable"] is True
            assert mig_body["state"]["config"]["execution_output_path"] is None
            assert len(server.commands("quit")) == 0
            assert mgr_a.get_local_session(sid) is None

            # Hand traffic to Server B on the shared store
            monkeypatch.setattr(expose_api, "session_manager", mgr_b)
            vars_res = client.get(f"/v1/sessions/{sid}/variables")
            assert vars_res.status_code == 200, vars_res.text
            assert vars_res.json()["variables"]["auth_token"] == [_SECRET_VALUE]

            id_res = client.get(f"/v1/sessions/{sid}/driver-id")
            assert id_res.status_code == 200
            assert id_res.json()["data"]["result"] == start_body["driver_id"]

            act_res = client.post(
                f"/v1/sessions/{sid}/action",
                json={"mode": "keyword", "keyword": "capture_pagesource", "params": []},
            )
            assert act_res.status_code == 200, act_res.text
            assert "Hello Migration" in act_res.json()["data"]["page_source"]
            assert server.sessions == 1
            assert len(server.commands("new_session")) == 1

            sess_b = mgr_b.get_local_session(sid)
            assert sess_b is not None
            assert sess_b.state.metadata.get("workspace_hash") == "ws-hash-123"
            assert _SECRET_VALUE in sess_b.elements.secrets
            assert sess_b.modules is not None
            assert "Dismiss" in sess_b.modules.modules
            assert len(sess_b.config.popup_rules) == 1
            assert sess_b.apis is not None
            assert sess_b.apis.global_defaults["base_url"] == "https://api.example.com"
            assert Path(sess_b.inline_templates["login_btn"]).read_bytes() == png_raw

            stop_res = client.delete(f"/v1/sessions/{sid}/stop")
            assert stop_res.status_code == 200
            assert len(server.commands("quit")) == 1
            assert store_b.get_state(sid) is None

            monkeypatch.setattr(expose_api, "session_manager", mgr_a)
            assert client.get(f"/v1/sessions/{sid}/variables").status_code == 404
    finally:
        store_a.close()
        store_b.close()


def test_export_and_import_session_across_independent_clusters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    store_a = SQLiteSessionStore(tmp_path / "cluster_a.db")
    store_b = SQLiteSessionStore(tmp_path / "cluster_b.db")
    mgr_a = SessionManager(store=store_a, instance_id="cluster-a", lease_ttl_s=60.0)
    mgr_b = SessionManager(store=store_b, instance_id="cluster-b", lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_a)
    png_raw = _png_bytes(4, 2, (9, 8, 7))

    try:
        with TestClient(expose_api.app) as client:
            sid, start_body = _start_appium_session(client)
            assert client.post(
                f"/v1/sessions/{sid}/templates",
                json={"name": "logo", "image_base64": base64.b64encode(png_raw).decode("ascii")},
            ).status_code == 200
            sess_a = mgr_a.get_local_session(sid)
            assert sess_a is not None
            sess_a.elements.elements["secret_key"] = [_SECRET_VALUE]
            sess_a.elements.secrets.add(_SECRET_VALUE)
            mgr_a.sync_state(sid)

            exp_res = client.post(f"/v1/sessions/{sid}/export")
            assert exp_res.status_code == 200, exp_res.text
            exported = exp_res.json()
            assert exported["config"]["execution_output_path"] is None
            assert exported["config"]["project_path"] is None
            assert _SECRET_VALUE in exported["element_secrets"]

            monkeypatch.setattr(expose_api, "session_manager", mgr_b)
            imp_res = client.post("/v1/sessions/import", json=exported)
            assert imp_res.status_code == 200, imp_res.text
            imp_body = imp_res.json()
            assert imp_body["driver_id"] == start_body["driver_id"]
            assert imp_body["instance_id"] == "cluster-b"
            assert server.sessions == 1

            sess_b = mgr_b.get_local_session(sid)
            assert sess_b is not None
            assert _SECRET_VALUE in sess_b.elements.secrets
            assert Path(sess_b.inline_templates["logo"]).read_bytes() == png_raw

            act_res = client.post(
                f"/v1/sessions/{sid}/action",
                json={"mode": "keyword", "keyword": "capture_pagesource", "params": []},
            )
            assert act_res.status_code == 200, act_res.text
            assert "Hello Migration" in act_res.json()["data"]["page_source"]
    finally:
        store_a.close()
        store_b.close()


def test_shutdown_detaches_migratable_and_terminates_sticky_or_inmemory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    db_file = tmp_path / "restart.db"
    store_1 = SQLiteSessionStore(db_file)
    mgr_1 = SessionManager(store=store_1, instance_id="restart-1", lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_1)

    store_2 = SQLiteSessionStore(db_file)
    mgr_2 = SessionManager(store=store_2, instance_id="restart-2", lease_ttl_s=60.0)
    mem_store = InMemorySessionStore()
    mgr_mem = SessionManager(store=mem_store, instance_id="mem-only", lease_ttl_s=60.0)

    try:
        with TestClient(expose_api.app) as client:
            sid, _ = _start_appium_session(client)
            sticky = _StickyDriver()
            sticky_session = SimpleNamespace(
                session_id="sticky-id",
                driver=sticky,
                is_busy=False,
                keyword_lock=asyncio.Lock(),
                optics=MagicMock(),
                inline_templates={},
                capture_driver_binding=lambda: DriverBinding(driver_type="sticky", migratable=False),
                snapshot_state=lambda **_: SessionState(session_id="sticky-id"),
            )
            mgr_1._local_runtimes["sticky-id"] = sticky_session  # type: ignore[assignment]

            mgr_1.shutdown()
            assert len(server.commands("quit")) == 0
            assert sticky.terminated is True

            persisted = store_2.get_state(sid)
            assert persisted is not None
            assert persisted.status == SessionStatus.DETACHED
            assert persisted.owner_instance_id is None

            resumed = mgr_2.get_or_rehydrate(sid)
            assert resumed is not None
            assert server.sessions == 1

            # In-memory store always terminates on shutdown
            monkeypatch.setattr(expose_api, "session_manager", mgr_mem)
            sid_mem, _ = _start_appium_session(client)
            assert mgr_mem.get_local_session(sid_mem) is not None
            mgr_mem.shutdown()
            assert len(server.commands("quit")) == 1
    finally:
        store_1.close()
        store_2.close()
        mem_store.close()


def test_strict_reattach_fails_closed_when_remote_session_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    store_a = SQLiteSessionStore(tmp_path / "dead_a.db")
    store_b = SQLiteSessionStore(tmp_path / "dead_b.db")
    mgr_a = SessionManager(store=store_a, instance_id=_SERVER_A, lease_ttl_s=60.0)
    mgr_b = SessionManager(store=store_b, instance_id=_SERVER_B, lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_a)

    try:
        with TestClient(expose_api.app) as client:
            sid, _ = _start_appium_session(client)
            exported = client.post(f"/v1/sessions/{sid}/export").json()
            assert client.post(f"/v1/sessions/{sid}/migrate").status_code == 200

            # Simulate expired remote Appium session
            server.answers["get_window_size"] = InvalidSessionIdException("invalid session id: session terminated")
            server.answers["getSession"] = InvalidSessionIdException("invalid session id: session terminated")

            mgr_rehydrate = SessionManager(store=store_a, instance_id="rehydrate-check", lease_ttl_s=60.0)
            with pytest.raises(OpticsError) as exc_info:
                mgr_rehydrate.get_or_rehydrate(sid)
            assert exc_info.value.code == Code.E0106
            assert mgr_rehydrate.get_local_session(sid) is None
            after_fail = store_a.get_state(sid)
            assert after_fail is not None
            assert after_fail.owner_instance_id is None
            assert server.sessions == 1

            # Also fail closed on cross-cluster /import and roll back stored row
            monkeypatch.setattr(expose_api, "session_manager", mgr_b)
            imp_res = client.post("/v1/sessions/import", json=exported)
            assert imp_res.status_code == 500
            assert imp_res.json()["detail"]["code"] == "E0106"
            assert store_b.get_state(sid) is None
    finally:
        store_a.close()
        store_b.close()


def test_non_migratable_drivers_and_playwright_cdp_existing_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = EventSDK(ConfigHandler(Config()))
    sel = SeleniumDriver(
        {"enabled": True, "url": "http://localhost:4444/wd/hub", "capabilities": {"browserName": "chrome"}},
        event_sdk=sdk,
    )
    monkeypatch.setattr(
        ble_mod.airhand,
        "Dongle",
        lambda *args, **kwargs: SimpleNamespace(identity="mock-dongle", close=lambda: None),
    )
    ble = ble_mod.BLEDriver(
        {"enabled": True, "capabilities": {"platform": "android", "frame": {"width": 100, "height": 200}}},
        event_sdk=sdk,
    )
    assert sel.supports_session_migration is False
    assert sel.can_migrate_session() is False
    assert ble.supports_session_migration is False
    assert ble.can_migrate_session() is False

    # API rejects /migrate and /import for sticky non-migratable drivers
    store = SQLiteSessionStore(tmp_path / "cap_gate.db")
    mgr = SessionManager(store=store, instance_id=_SERVER_A, lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr)

    try:
        sticky = _StickyDriver()
        sticky_state = SessionState(
            session_id="sticky-api",
            config=Config(remote_caller=True).model_dump(mode="json"),
            driver_binding=DriverBinding(driver_type="selenium", endpoint="http://localhost:4444", migratable=False),
            status=SessionStatus.ACTIVE,
            owner_instance_id=_SERVER_A,
        )
        store.put_state(sticky_state)
        sticky_session = SimpleNamespace(
            session_id="sticky-api",
            driver=sticky,
            is_busy=False,
            keyword_lock=asyncio.Lock(),
            optics=MagicMock(),
            inline_templates={},
            capture_driver_binding=lambda: sticky_state.driver_binding,
            state=sticky_state,
        )
        mgr._local_runtimes["sticky-api"] = sticky_session  # type: ignore[assignment]

        with TestClient(expose_api.app) as client:
            mig_res = client.post("/v1/sessions/sticky-api/migrate")
            assert mig_res.status_code == 400
            assert mig_res.json()["detail"]["code"] == "E0105"

            imp_res = client.post("/v1/sessions/import", json=sticky_state.model_dump(mode="json"))
            assert imp_res.status_code == 400
            assert imp_res.json()["detail"]["code"] == "E0105"
    finally:
        store.close()

    # Playwright remote CDP context="existing" vs context="new"
    starter, context, pw_state = _make_fake_playwright(urls=["https://app.example.test/tab1", "https://app.example.test/tab2"])
    monkeypatch.setattr(pw_mod, "async_playwright", starter)

    pw_new = pw_mod.Playwright(
        {"url": "ws://cdp:9222", "capabilities": {"protocol": "cdp", "context": "new"}}
    )
    pw_new._browser = object()
    pw_new.page = context.pages[0]
    assert pw_new.can_migrate_session() is False

    pw_existing = pw_mod.Playwright(
        {
            "url": "ws://cdp:9222/browser",
            "capabilities": {"protocol": "cdp", "context": "existing", "headers": {"Authorization": "Bearer tok"}},
        }
    )
    pw_existing.launch_app()
    assert context.pages[1] is not None
    pw_existing.page = context.pages[1]
    assert pw_existing.can_migrate_session() is True
    params = pw_existing.get_reattach_params()
    assert params["endpoint"] == "ws://cdp:9222/browser"
    assert params["reattach_handle"] == "https://app.example.test/tab2"

    pw_existing.detach()
    assert pw_state["browser_closed"] is True
    assert pw_state["pw_stopped"] is True
    assert context.pages[1].closed is False
    pw_state["browser_closed"] = False

    pw_target = pw_mod.Playwright(
        {
            "url": "ws://cdp:9222/browser",
            "capabilities": {"protocol": "cdp", "context": "existing", "headers": {"Authorization": "Bearer tok"}},
        }
    )
    assert pw_target.reattach(params, strict=True) == "PLAYWRIGHT_SESSION"
    assert pw_target.page is not None
    assert pw_target.page.url == "https://app.example.test/tab2"
    assert "https://app.example.test/tab2" in pw_state["brought_to_front"]
    pw_target.terminate()

    empty_starter, _, _ = _make_fake_playwright(has_context=False)
    monkeypatch.setattr(pw_mod, "async_playwright", empty_starter)
    pw_fail = pw_mod.Playwright({"url": "ws://cdp:9222/browser", "capabilities": {"protocol": "cdp", "context": "existing"}})
    with pytest.raises(OpticsError) as pw_exc:
        pw_fail.reattach(params, strict=True)
    assert pw_exc.value.code == Code.E0106


def _assert_split_brain_guards(
    mgr_a: SessionManager,
    mgr_b: SessionManager,
    store_b: SQLiteSessionStore,
    clock: list[float],
    server: AppiumServer,
    client: TestClient,
) -> None:
    sid2, _ = _start_appium_session(client)
    clock[0] += 100.0
    assert mgr_b.get_or_rehydrate(sid2) is not None
    assert mgr_a.sync_state(sid2) is None
    after_sync = store_b.get_state(sid2)
    assert after_sync is not None
    assert after_sync.owner_instance_id == _SERVER_B
    with pytest.raises(SessionOwnedElsewhere):
        mgr_a.get_session(sid2)
    assert mgr_a.get_local_session(sid2) is None
    assert len(server.commands("quit")) == 0

    sid3, _ = _start_appium_session(client)
    clock[0] += 100.0
    assert mgr_b.get_or_rehydrate(sid3) is not None
    with pytest.raises(SessionOwnedElsewhere):
        mgr_a.detach_session(sid3)
    assert mgr_a.get_local_session(sid3) is None
    assert len(server.commands("quit")) == 0

    sid4, _ = _start_appium_session(client)
    mgr_b.terminate_session(sid4)
    assert mgr_a.get_session(sid4) is None
    assert mgr_a.get_local_session(sid4) is None
    assert len(server.commands("quit")) == 0


def test_lease_contention_busy_refusal_ttl_expiry_and_split_brain_fencing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    db_file = tmp_path / "lease.db"
    store_a = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    store_b = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    mgr_a = SessionManager(store=store_a, instance_id=_SERVER_A, lease_ttl_s=30.0)
    mgr_b = SessionManager(store=store_b, instance_id=_SERVER_B, lease_ttl_s=30.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_a)

    try:
        with TestClient(expose_api.app) as client:
            sid, _ = _start_appium_session(client)
            sess_a = mgr_a.get_local_session(sid)
            assert sess_a is not None

            # While Server A holds a live lease, Server B receives 409 E0707
            monkeypatch.setattr(expose_api, "session_manager", mgr_b)
            for method, path, body in (
                ("get", f"/v1/sessions/{sid}/variables", None),
                ("post", f"/v1/sessions/{sid}/action", {"mode": "keyword", "keyword": "capture_pagesource", "params": []}),
                ("post", f"/v1/sessions/{sid}/migrate", None),
            ):
                res = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
                assert res.status_code == 409, res.text
                assert res.json()["detail"]["code"] == "E0707"

            exported_a = mgr_a.export_state(sid).model_dump(mode="json")
            imp_conflict = client.post("/v1/sessions/import", json=exported_a)
            assert imp_conflict.status_code == 409
            assert imp_conflict.json()["detail"]["code"] == "E0707"

            # Busy refusal on Server A (in-flight action and active SSE stream)
            monkeypatch.setattr(expose_api, "session_manager", mgr_a)
            sess_a.runtime.in_flight_actions = 1
            busy_action_res = client.post(f"/v1/sessions/{sid}/migrate")
            sess_a.runtime.in_flight_actions = 0
            assert busy_action_res.status_code == 409
            assert busy_action_res.json()["detail"]["code"] == "E0707"

            sess_a.runtime.active_streams = 1
            busy_stream_res = client.post(f"/v1/sessions/{sid}/migrate")
            sess_a.runtime.active_streams = 0
            assert busy_stream_res.status_code == 409
            assert busy_stream_res.json()["detail"]["code"] == "E0707"

            # TTL expiry reclaim + split-brain fencing checks
            _assert_split_brain_guards(mgr_a, mgr_b, store_b, clock, server, client)
    finally:
        store_a.close()
        store_b.close()


@pytest.mark.parametrize(
    ("mutator", "expected_status", "expected_code"),
    [
        ("project_path", 400, "E0501"),
        ("storage_state", 400, "E0501"),
        ("env_url", 400, "E0501"),
        ("credentials_path", 400, "E0501"),
        ("user_data_dir", 400, "E0501"),
        ("traversal_template", 400, "E0503"),
        ("bad_base64", 400, "E0503"),
        ("not_an_image", 422, "E0304"),
        ("oversized_template", 400, "E0503"),
    ],
)
def test_import_rejects_unsafe_paths_and_malformed_templates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutator: str,
    expected_status: int,
    expected_code: str,
) -> None:
    store = SQLiteSessionStore(tmp_path / "sec.db")
    mgr = SessionManager(store=store, instance_id=_SERVER_A, lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr)
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    if mutator == "oversized_template":
        monkeypatch.setattr(expose_api, "MAX_EXPORT_INLINE_TEMPLATE_BYTES", 16)

    valid_b64 = base64.b64encode(_png_bytes()).decode("ascii")
    payload = SessionState(
        session_id="import-sec-1",
        config=Config(remote_caller=True, driver_sources=[{"appium": {"enabled": True, "url": _APPIUM_URL, "capabilities": {"platformName": "Android"}}}]).model_dump(mode="json"),
        driver_binding=DriverBinding(driver_type="appium", endpoint=_APPIUM_URL, reattach_handle="app-1", migratable=True),
        status=SessionStatus.DETACHED,
    ).model_dump(mode="json")

    if mutator == "project_path":
        payload["config"]["project_path"] = "/etc/secret-proj"
    elif mutator == "storage_state":
        payload["config"]["driver_sources"] = [{"playwright": {"enabled": True, "url": "ws://cdp:9222", "capabilities": {"storage_state": "/tmp/auth.json"}}}]
    elif mutator == "env_url":
        payload["config"]["driver_sources"] = [{"playwright": {"enabled": True, "url": "ws://$SECRET_HOST/cdp", "capabilities": {}}}]
    elif mutator == "credentials_path":
        payload["config"]["llm_models"] = [{"gemini": {"enabled": True, "capabilities": {"credentials_path": "/tmp/sa.json"}}}]
    elif mutator == "user_data_dir":
        payload["config"]["driver_sources"] = [{"playwright": {"enabled": True, "capabilities": {"user_data_dir": "/tmp/chrome"}}}]
    elif mutator == "traversal_template":
        payload["inline_templates"] = {"../escape": valid_b64}
    elif mutator == "bad_base64":
        payload["inline_templates"] = {"bad": "not-valid-base64!!!"}
    elif mutator == "not_an_image":
        payload["inline_templates"] = {"notimg": base64.b64encode(b"not-an-image").decode("ascii")}
    elif mutator == "oversized_template":
        payload["inline_templates"] = {"big": valid_b64}

    try:
        with TestClient(expose_api.app) as client:
            res = client.post("/v1/sessions/import", json=payload)
            assert res.status_code == expected_status, res.text
            assert res.json()["detail"]["code"] == expected_code
            assert store.get_state("import-sec-1") is None
    finally:
        store.close()


def test_mcp_cross_process_rehydration_and_owner_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AppiumServer(
        page=_PAGE_XML,
        answers={"getSession": {"platformName": "Android", "automationName": "UiAutomator2"}},
    )
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    db_file = tmp_path / "mcp_shared.db"
    store_serve = SQLiteSessionStore(db_file)
    store_mcp = SQLiteSessionStore(db_file)
    mgr_serve = SessionManager(store=store_serve, instance_id="serve-proc", lease_ttl_s=60.0)
    mgr_mcp = SessionManager(store=store_mcp, instance_id="mcp-proc", lease_ttl_s=60.0)
    monkeypatch.setattr(expose_api, "session_manager", mgr_serve)
    monkeypatch.setattr(mcp_server, "_STATES", {})
    monkeypatch.setattr(mcp_server, "_ENDED", {})
    caller_name = [""]
    monkeypatch.setattr(mcp_server, "_caller", lambda: caller_name[0])

    async def exercise_mcp(served_sid: str) -> None:
        # 1. Session created in `optics serve` and detached is rehydrated by `optics mcp`
        page_src = await mcp_server._observe(served_sid, "capture_pagesource")
        assert "Hello Migration" in page_src["page_source"]
        assert served_sid in mcp_server._STATES

        # 2. HTTP MCP caller sets mcp_owner; another caller is isolated
        caller_name[0] = "alice"
        cfg = mcp_server._session_config(
            "appium",
            _APPIUM_URL,
            {"platformName": "Android", "automationName": "UiAutomator2"},
            ["appium_page_source"],
        )
        reply = await mcp_server._start("appium", "", cfg)
        assert not reply.is_error
        owned_sids = [s for s in mcp_server._STATES if s != served_sid]
        assert len(owned_sids) == 1
        sid_alice = owned_sids[0]
        alice_state = store_mcp.get_state(sid_alice)
        assert alice_state is not None
        assert alice_state.metadata.get("mcp_owner") == "alice"

        mgr_mcp.detach_session(sid_alice)
        mcp_server._STATES.clear()

        caller_name[0] = "bob"
        assert await mcp_server._rehydrate_slot(sid_alice) is None
        with pytest.raises(ToolError):
            await mcp_server._observe(sid_alice, "capture_pagesource")

        caller_name[0] = "alice"
        resumed_slot = await mcp_server._rehydrate_slot(sid_alice)
        assert resumed_slot is not None
        assert server.sessions == 2

    try:
        with TestClient(expose_api.app) as client:
            sid, _ = _start_appium_session(client)
            assert client.post(f"/v1/sessions/{sid}/migrate").status_code == 200

        monkeypatch.setattr(expose_api, "session_manager", mgr_mcp)
        asyncio.run(exercise_mcp(sid))
    finally:
        store_serve.close()
        store_mcp.close()


def test_serve_multi_worker_guard_and_sqlite_store_uri_and_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[tuple] = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: launched.append((args, kwargs)))

    monkeypatch.delenv(ENV_SESSION_STORE, raising=False)
    with pytest.raises(ValueError, match=ENV_SESSION_STORE):
        serve.run_uvicorn_server(workers=2)
    with pytest.raises(ValueError, match="workers must be at least 1"):
        serve.run_uvicorn_server(workers=0)

    db_file = tmp_path / "workers.db"
    monkeypatch.setenv(ENV_SESSION_STORE, f"sqlite:///{db_file.as_posix()}")
    serve.run_uvicorn_server(host="127.0.0.1", port=8011, workers=2)
    assert len(launched) == 1
    assert launched[0][1]["workers"] == 2

    # Store URI parsing and Windows sqlite:////C:/... normalization
    assert isinstance(create_session_store("memory"), InMemorySessionStore)
    mem_sqlite = create_session_store("sqlite://:memory:")
    assert isinstance(mem_sqlite, SQLiteSessionStore)
    mem_sqlite.close()

    assert _sqlite_path_from_uri("sqlite:////C:/tmp/s.db") == "C:/tmp/s.db"
    parsed_win = create_session_store(f"sqlite:///{db_file.as_posix()}")
    assert isinstance(parsed_win, SQLiteSessionStore)
    parsed_win.close()

    with pytest.raises(OpticsError) as uri_exc:
        create_session_store("redis://localhost:6379/0")
    assert uri_exc.value.code == Code.E0501

    # Atomic lease race between two SQLite connections
    clock = [500.0]
    conn_a = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    conn_b = SQLiteSessionStore(db_file, clock=lambda: clock[0])
    try:
        conn_a.put_state(SessionState(session_id="race-1", status=SessionStatus.DETACHED))
        assert conn_a.acquire_lease("race-1", _SERVER_A, 10.0) is True
        assert conn_b.acquire_lease("race-1", _SERVER_B, 10.0) is False
        clock[0] = 520.0
        assert conn_a.renew_lease("race-1", _SERVER_A, 10.0) is False
        assert conn_b.acquire_lease("race-1", _SERVER_B, 10.0) is True
        conn_a.release_lease("race-1", _SERVER_A)
        after = conn_b.get_state("race-1")
        assert after is not None
        assert after.owner_instance_id == _SERVER_B
    finally:
        conn_a.close()
        conn_b.close()


def test_linear_env_scanner_handles_valid_and_adversarial_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOST_VAR", "grid.local")
    monkeypatch.delenv("PORT_VAR", raising=False)
    monkeypatch.delenv("UNSET_VAR", raising=False)
    monkeypatch.setenv("B_VAR", "beta")

    sample = "https://$HOST_VAR:${PORT_VAR:-8080}/$$literal/${UNSET_VAR:-}"
    assert env_names(sample) == ["HOST_VAR", "PORT_VAR", "UNSET_VAR"]
    assert expand_env(sample) == "https://grid.local:8080/$literal/"

    assert env_names("${A_VAR:-$B_VAR}") == ["A_VAR"]
    monkeypatch.delenv("A_VAR", raising=False)
    assert expand_env("${A_VAR:-$B_VAR}") == "$B_VAR"
    assert env_names("${A_VAR:-unclosed$B_VAR") == ["B_VAR"]
    assert expand_env("${A_VAR:-unclosed$B_VAR") == "${A_VAR:-unclosedbeta"

    polynomial_input = "${{A:-" + "${{A:-|" * 5000
    assert env_names(polynomial_input) == []
    assert expand_env(polynomial_input) == polynomial_input

    monkeypatch.delenv("MISSING_REQUIRED_ENV", raising=False)
    with pytest.raises(OpticsError) as env_exc:
        expand_env("$MISSING_REQUIRED_ENV")
    assert env_exc.value.code == Code.E0501
