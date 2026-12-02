import asyncio
import base64
from pathlib import Path
from threading import Event

import cv2
import httpx
import numpy as np
import pytest
from appium import webdriver
from fastapi.testclient import TestClient
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.session_manager import SessionManager
from tests.units.fake_appium import AppiumServer


SESSIONS = "/v1/sessions"
START_CONFIG = {
    "driver_sources": [{"appium": {
        "url": "http://appium.test:4723",
        "capabilities": {"platformName": "Android", "appPackage": "com.example.app", "udid": "device-1"},
    }}],
    "elements_sources": [],
    "elements_csv": "element_name,element_id\nbutton,Continue\n",
}


@pytest.fixture
def server(monkeypatch):
    backend = AppiumServer()
    monkeypatch.setattr(webdriver, "Remote", backend.remote)
    manager = SessionManager()
    monkeypatch.setattr(expose_api, "session_manager", manager)
    yield backend
    expose_api.session_manager.terminate_all()
    if manager is not expose_api.session_manager:
        manager.terminate_all()


@pytest.fixture
def client(server):
    with TestClient(expose_api.app) as test_client:
        yield test_client


def started_session(response):
    response.raise_for_status()
    return response.json()


@pytest.mark.parametrize("destination", ["same-store", "fresh-store", "lazy-lookup"])
def test_idle_appium_session_keeps_backend_id_and_state(server, client, monkeypatch, destination):
    started = started_session(client.post(f"{SESSIONS}/start", json=START_CONFIG))
    sid = started["session_id"]
    url = f"{SESSIONS}/{sid}"
    old = expose_api.session_manager.get_session(sid)
    old.state.metadata["workspace_hash"] = "frame-hash"
    raw = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    encoded = base64.b64encode(raw).decode("ascii")
    client.post(f"{url}/templates", json={"name": "button", "image_base64": encoded}).raise_for_status()
    exported = client.post(f"{url}/export")
    exported.raise_for_status()
    snapshot = exported.json()
    assert snapshot["inline_templates"] == {"button": encoded}
    assert snapshot["driver_binding"]["device_id"] == "device-1"
    assert client.post(f"{SESSIONS}/import", json=snapshot).status_code == 409

    detached = client.post(f"{url}/migrate")
    assert detached.json() == {"session_id": sid, "status": "detached"}
    assert expose_api.session_manager.get_session(sid) is None
    assert not Path(old._session_dir).exists()
    assert server.commands("quit") == []

    if destination == "fresh-store":
        monkeypatch.setattr(expose_api, "session_manager", SessionManager())
    if destination != "lazy-lookup":
        response = client.post(f"{SESSIONS}/import", json=snapshot)
        response.raise_for_status()
        assert response.json()["driver_id"] == started["driver_id"]
    driver_id = client.get(f"{url}/driver-id").json()["data"]["result"]
    resumed = expose_api.session_manager.get_session(sid)
    assert (driver_id, server.sessions) == (started["driver_id"], 1)
    assert Path(resumed.inline_templates["button"]).read_bytes() == raw
    assert resumed.state.metadata["workspace_hash"] == "frame-hash"
    assert client.get(f"{url}/variables").json() == {"variables": {"button": ["Continue"]}}
    client.post(f"{url}/action", json={"mode": "keyword", "keyword": "launch_app"}).raise_for_status()
    assert server.commands("activate_app") == [("activate_app", "com.example.app")]
    client.delete(f"{url}/stop").raise_for_status()
    assert server.commands("quit") == [("quit",)]


def test_failed_appium_attachment_does_not_create_a_backend_session(server, client, monkeypatch):
    started = started_session(client.post(f"{SESSIONS}/start", json=START_CONFIG))
    url = f"{SESSIONS}/{started['session_id']}"
    snapshot = client.post(f"{url}/export").json()
    client.post(f"{url}/migrate").raise_for_status()
    server.answers["get_window_size"] = InvalidSessionIdException("expired")

    assert client.get(f"{url}/driver-id").status_code == 502
    target = SessionManager()
    monkeypatch.setattr(expose_api, "session_manager", target)
    assert client.post(f"{SESSIONS}/import", json=snapshot).status_code == 502
    assert client.get(f"{url}/driver-id").status_code == 404
    assert (server.sessions, server.commands("quit")) == (1, [])


def test_unsupported_driver_cannot_migrate(client):
    config = Config(driver_sources=[{"selenium": {
        "enabled": True, "capabilities": {"browserName": "chrome"},
    }}])
    manager = expose_api.session_manager
    sid = manager.create_session(config, None, None, None, None)
    assert client.post(f"{SESSIONS}/{sid}/migrate").status_code == 409
    assert client.post(f"{SESSIONS}/{sid}/export").status_code == 409
    assert client.get(f"{SESSIONS}/{sid}/variables").status_code == 200


@pytest.mark.asyncio
async def test_busy_keyword_blocks_migration_after_request_cancellation(server):
    entered, release = Event(), Event()

    def press(*_):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test did not release Appium command")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=expose_api.app), base_url="http://testserver") as client:
        started = started_session(await client.post(f"{SESSIONS}/start", json=START_CONFIG))
        url = f"{SESSIONS}/{started['session_id']}"
        server.answers["get_window_size"] = press
        action = asyncio.create_task(client.post(f"{url}/action", json={
            "mode": "keyword", "keyword": "launch_app",
        }))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            action.cancel()
            with pytest.raises(asyncio.CancelledError):
                await action
            assert (await client.post(f"{url}/migrate")).status_code == 409
        finally:
            release.set()
        async with asyncio.timeout(5):
            while (response := await client.post(f"{url}/migrate")).status_code == 409:
                await asyncio.sleep(0.01)
        assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["events", "workspace/stream"])
async def test_open_stream_blocks_migration_until_disconnect(server, route):
    connected, disconnect = asyncio.Event(), asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start" and message["status"] == 200:
            connected.set()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=expose_api.app), base_url="http://testserver") as client:
        started = started_session(await client.post(f"{SESSIONS}/start", json=START_CONFIG))
        url = f"{SESSIONS}/{started['session_id']}"
        stream = asyncio.create_task(expose_api.app({
            "type": "http", "method": "GET", "path": f"{url}/{route}",
            "headers": [(b"host", b"testserver")], "query_string": b"", "scheme": "http",
        }, receive, send))
        try:
            await asyncio.wait_for(connected.wait(), 5)
            assert (await client.post(f"{url}/migrate")).status_code == 409
        finally:
            disconnect.set()
            await asyncio.wait_for(stream, 5)
        assert (await client.post(f"{url}/migrate")).status_code == 200
