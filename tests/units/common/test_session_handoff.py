"""Exercise HTTP handoff with two independent managers and one remote backend."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient

from optics_framework.common import expose_api
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.optics_builder import DeviceFactory, OpticsBuilder
from optics_framework.common.session_manager import SessionManager


class RemoteDriver:
    def __init__(self, backend, migratable):
        self.backend = backend
        self.supports_session_migration = migratable
        self.attached = False

    def attach_screen(self, read):
        pass

    def launch_app(self, **kwargs):
        self.backend.launches += 1
        self.backend.alive = self.attached = True
        return "remote-session"

    def launch_other_app(self, app_name, event_name=None):
        assert self.attached
        self.backend.foreground = app_name

    def get_driver_session_id(self):
        return "remote-session" if self.attached else None

    def attach_existing_session(self, driver_id):
        if not self.backend.alive or driver_id != "remote-session":
            raise OpticsError(Code.E0106)
        self.attached = True

    def detach(self):
        self.attached = False

    def terminate(self):
        if self.attached:
            self.backend.quits += 1
            self.backend.alive = self.attached = False


@pytest.fixture
def handoff(monkeypatch):
    backend = SimpleNamespace(launches=0, quits=0, alive=False, foreground=None)
    source, destination = SessionManager(), SessionManager()
    driver = RemoteDriver(backend, migratable=True)
    drivers = iter((driver, RemoteDriver(backend, True), RemoteDriver(backend, True)))
    monkeypatch.setattr(DeviceFactory, "get_driver", lambda *a, **kw: InstanceFallback([next(drivers)]))
    monkeypatch.setenv("OPTICS_API_TOKEN", "handoff-test-token")
    monkeypatch.setattr(expose_api, "session_manager", source)
    with TestClient(expose_api.app, headers={"Authorization": "Bearer handoff-test-token"}) as client:
        result = client.post("/v1/sessions/start", json={"driver_sources": [
            {"appium": {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}},
            {"playwright": {"enabled": False, "capabilities": {"headers": {"X-Provider": "private-provider-value"}}}},
        ]})
        assert result.status_code == 200, result.text
        yield client, source, destination, backend, driver, "/v1/sessions/" + result.json()["session_id"]
    source.terminate_all()
    destination.terminate_all()


def test_http_handoff_continues_the_same_remote_session(handoff, monkeypatch):
    client, source, destination, backend, _, path = handoff
    assert client.post(path + "/action", json={
        "keyword": "Launch Other App", "params": ["com.example.other"], "mode": "keyword"
    }).status_code == 200
    assert client.post(path + "/action", json={
        "keyword": "Get Driver Session Id", "params": ["store_as=driver"], "mode": "keyword"
    }).status_code == 200
    raw = cv2.imencode(".png", np.zeros((2, 2, 3), np.uint8))[1].tobytes()
    image = base64.b64encode(raw).decode("ascii")
    assert client.post(path + "/templates", json={"name": "button", "image_base64": image}).status_code == 200

    export = client.post(path + "/export")
    assert export.status_code == 200, export.text
    assert "private-provider-value" not in export.text
    assert client.post("/v1/sessions/import", json=export.json()).status_code == 409
    moved = client.post(path + "/migrate")
    assert moved.status_code == 200, moved.text
    assert client.post(path + "/migrate").json() == moved.json()
    assert client.get(path + "/variables").status_code == 409
    source.terminate_all()
    assert (backend.launches, backend.quits, backend.foreground) == (1, 0, "com.example.other")

    monkeypatch.setattr(expose_api, "session_manager", destination)
    imported = client.post("/v1/sessions/import", json=moved.json())
    assert imported.status_code == 200, imported.text
    assert imported.json()["session_id"] == path.rsplit("/", 1)[1]
    assert imported.json()["driver_id"] == "remote-session"
    assert client.post("/v1/sessions/import", json=moved.json()).json() == imported.json()
    assert client.post("/v1/sessions/import", json={**moved.json(), "driver_id": "different"}).status_code == 409
    assert client.get(path + "/variables").json() == {"variables": {"driver": ["remote-session"]}}
    assert client.post(path + "/export").json()["inline_templates"] == {"button": image}
    assert client.delete(path + "/stop").status_code == 200
    assert (backend.launches, backend.quits, backend.foreground) == (1, 1, "com.example.other")


def test_an_old_transfer_cannot_be_replayed_on_its_original_destination(handoff, monkeypatch):
    client, _, destination, backend, _, path = handoff
    first = client.post(path + "/migrate").json()
    monkeypatch.setattr(expose_api, "session_manager", destination)
    assert client.post("/v1/sessions/import", json=first).status_code == 200
    second = client.post(path + "/migrate").json()
    third = SessionManager()
    monkeypatch.setattr(expose_api, "session_manager", third)
    try:
        assert client.post("/v1/sessions/import", json=second).status_code == 200
        monkeypatch.setattr(expose_api, "session_manager", destination)
        assert client.post("/v1/sessions/import", json=first).status_code == 409
        assert (backend.launches, backend.quits) == (1, 0)
    finally:
        third.terminate_all()


@pytest.mark.parametrize("reason", ["unsupported", "unverified-source", "dead"])
def test_http_handoff_fails_without_replacing_the_session(handoff, monkeypatch, reason):
    client, _, destination, backend, driver, path = handoff
    if reason == "unsupported":
        driver.supports_session_migration = False
        assert client.post(path + "/migrate").status_code == 409
        assert client.get(path + "/driver-id").status_code == 200
    elif reason == "unverified-source":
        def refuse_detach():
            raise OpticsError(Code.E0102, message="Cannot verify this session for handoff.")

        monkeypatch.setattr(driver, "detach", refuse_detach)
        assert client.post(path + "/migrate").status_code == 409
        assert client.get(path + "/driver-id").json()["data"]["result"] == "remote-session"
        assert client.post(path + "/export").json()["transfer_id"] is None
    else:
        moved = client.post(path + "/migrate")
        assert moved.status_code == 200, moved.text
        backend.alive = False
        monkeypatch.setattr(expose_api, "session_manager", destination)
        assert client.post("/v1/sessions/import", json=moved.json()).status_code == 409
        assert client.get(path + "/driver-id").status_code == 404
    assert (backend.launches, backend.quits) == (1, 0)


@pytest.mark.parametrize("resource", ["action", "events", "workspace/stream"])
def test_handoff_waits_until_requests_and_streams_finish(handoff, monkeypatch, resource):
    client, _, _, backend, driver, path = handoff
    started, release = Event(), Event()

    def block():
        started.set()
        assert release.wait(5)

    async def stream(*args):
        await asyncio.to_thread(block)
        yield {"data": "complete"}

    def launch_other_app(app_name, event_name=None):
        block()
        backend.foreground = app_name

    monkeypatch.setattr(expose_api, "event_generator", stream)
    monkeypatch.setattr(expose_api, "workspace_generator", stream)
    monkeypatch.setattr(driver, "launch_other_app", launch_other_app)
    with ThreadPoolExecutor() as pool:
        if resource == "action":
            request = pool.submit(client.post, path + "/action", json={
                "keyword": "Launch Other App", "params": ["com.example.other"], "mode": "keyword"
            })
        else:
            request = pool.submit(client.get, path + "/" + resource)
        try:
            assert started.wait(5)
            assert client.post(path + "/migrate").status_code == 409
        finally:
            release.set()
        assert request.result(timeout=5).status_code == 200
    assert client.post(path + "/migrate").status_code == 200


def test_a_cancelled_action_blocks_handoff_until_its_driver_returns(handoff, monkeypatch):
    server, _, _, _, driver, path = handoff
    started, release, finished = Event(), Event(), Event()

    def launch_other_app(app_name, event_name=None):
        started.set()
        try:
            assert release.wait(5)
        finally:
            finished.set()

    monkeypatch.setattr(driver, "launch_other_app", launch_other_app)
    async def disconnect():
        async with AsyncClient(
            transport=ASGITransport(app=expose_api.app), base_url="http://testserver",
            headers={"Authorization": "Bearer handoff-test-token"},
        ) as client:
            action = asyncio.create_task(client.post(path + "/action", json={
                "keyword": "Launch Other App", "params": ["com.example.other"], "mode": "keyword",
            }))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                action.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await action
                assert (await client.post(path + "/migrate")).status_code == 409
            finally:
                release.set()
                await asyncio.to_thread(finished.wait, 5)

    server.portal.call(disconnect)


@pytest.mark.parametrize(
    "problem", ["no-operator-token", "secret", "api-cookie", "local-settings", "unsafe-template", "multi-source"],
)
def test_handoff_does_not_export_secrets_or_import_local_resources(handoff, monkeypatch, problem):
    client, _, destination, backend, _, path = handoff
    if problem == "no-operator-token":
        monkeypatch.delenv("OPTICS_API_TOKEN")
        assert client.post(path + "/export").status_code == 403
        return
    if problem == "secret":
        assert client.put(path + "/modules", json={
            "modules_csv": "", "elements_csv": "Element_Name,Element_ID\nprivate,@:private-value\n",
        }).status_code == 200
    if problem == "api-cookie":
        assert client.post(path + "/api", json={"collections": {"example": {
            "name": "Example", "base_url": "https://appium.test", "global_headers": {"Cookie": "sid=private-value"},
        }}}).status_code == 204
    if problem in {"secret", "api-cookie"}:
        response = client.post(path + "/migrate")
        assert response.status_code == 409
        assert "private-value" not in response.text
        assert client.get(path + "/driver-id").status_code == 200
        return
    moved = client.post(path + "/migrate").json()
    if problem == "local-settings":
        moved["config"]["event_attributes_json"] = "local-file.json"
    elif problem == "multi-source":
        moved["config"]["elements_sources"] = [{
            "camera_screenshot": {"enabled": False},
            "appium_find_element": {"enabled": True},
        }]
        monkeypatch.setattr(OpticsBuilder, "get_element_source", lambda _: None)
    else:
        moved["inline_templates"] = {"../outside": "aW1hZ2U="}
    monkeypatch.setattr(expose_api, "session_manager", destination)
    response = client.post("/v1/sessions/import", json=moved)
    assert response.status_code == (409 if problem == "local-settings" else 422)
    assert client.get(path + "/driver-id").status_code == 404
    assert (backend.launches, backend.quits) == (1, 0)
