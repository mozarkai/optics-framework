"""End-to-end serve journey tests for GHSA-gfv9-ggjp-685w (Invoke API SSRF)."""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import urllib3
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.error import Code
from optics_framework.common.optics_builder import OpticsBuilder
from tests.units.fakes import Phone, PhoneDriver


class _RecordingServer(ThreadingHTTPServer):
    requests_seen: list[tuple[str, str, dict[str, str]]]
    responder: object


class _Handler(BaseHTTPRequestHandler):
    server: _RecordingServer

    def _handle(self, method: str) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.requests_seen.append((method, self.path, headers))
        status, extra_headers, payload = self.server.responder(method, self.path, headers)
        data = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        self._handle("POST")

    def log_message(self, *args) -> None:
        pass


def _start_server(responder) -> _RecordingServer:
    server = _RecordingServer(("127.0.0.1", 0), _Handler)
    server.requests_seen = []
    server.responder = responder
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server


@pytest.fixture
def secret_backend():
    server = _start_server(lambda _m, _p, _h: (200, (), {"role": "instance-admin", "secret": "aws-secret-key"}))
    yield server
    server.shutdown()
    server.server_close()


def _stub_driver_launch(monkeypatch) -> None:
    """Provide an in-process fake driver so /v1/sessions/start and /action run without Appium or a browser."""
    def fake_driver(self):
        driver = InstanceFallback([PhoneDriver(Phone([]))])
        self._instances["driver"] = driver
        return driver

    monkeypatch.setattr(OpticsBuilder, "instantiate_driver", fake_driver)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.delenv("OPTICS_API_ALLOWED_HOSTS", raising=False)
    _stub_driver_launch(monkeypatch)
    with TestClient(expose_api.app) as c:
        yield c


def _api_data(base_url: str, endpoint: str = "/secret", method: str = "GET", headers: dict[str, str] | None = None) -> dict:
    return {
        "api": {
            "collections": {
                "internal": {
                    "name": "Internal",
                    "base_url": base_url,
                    "apis": {
                        "fetch": {
                            "name": "Fetch",
                            "endpoint": endpoint,
                            "request": {"method": method, "headers": headers or {}, "timeout": 2},
                        }
                    },
                }
            }
        }
    }


def _start_session(client: TestClient, api_data: dict | None = None) -> str:
    payload: dict = {"driver_sources": ["appium"], "elements_sources": []}
    if api_data is not None:
        payload["api_data"] = api_data
    resp = client.post("/v1/sessions/start", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["session_id"]


def _invoke(client: TestClient, session_id: str, api_id: str = "internal.fetch"):
    return client.post(
        f"/v1/sessions/{session_id}/action",
        json={"mode": "keyword", "keyword": "Invoke API", "params": [api_id]},
    )


def test_remote_serve_refuses_invoke_api_to_loopback_from_start_and_add_api(client, secret_backend):
    url = f"http://127.0.0.1:{secret_backend.server_port}"
    session_id = _start_session(client, api_data=_api_data(url))
    try:
        resp = _invoke(client, session_id)
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == str(Code.E0501)
        assert secret_backend.requests_seen == []

        # Also refused when supplied through POST /v1/sessions/{id}/api with an absolute endpoint override.
        add = client.post(
            f"/v1/sessions/{session_id}/api",
            json=_api_data("https://example.com", endpoint=f"{url}/override"),
        )
        assert add.status_code == 204
        resp2 = _invoke(client, session_id)
        assert resp2.status_code == 400
        assert resp2.json()["detail"]["code"] == str(Code.E0501)
        assert secret_backend.requests_seen == []
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


_REDOS = {"pattern": "^(a+)+$"}
_NO_REGEX = "Leave pattern and patternProperties out"


@pytest.mark.parametrize("schema, code, reason, hint", [
    pytest.param({"properties": {"role": {"type": "integr"}}}, Code.E0501,
                 "collections.internal.apis.fetch.expected_result.json_schema: not a valid JSON Schema at $.properties.role.type",
                 "this request's api_data", id="an invalid schema"),
    # A regex runs to its end however long it takes, so a remote caller's schema may not hold one.
    pytest.param({"properties": {"role": _REDOS}}, Code.E0406, "json_schema holds pattern or patternProperties", _NO_REGEX, id="a pattern"),
    pytest.param({"$defs": {"data": {"enum": [_REDOS]}}, "$ref": "#/$defs/data/enum/0"}, Code.E0406,
                 "json_schema holds pattern or patternProperties", _NO_REGEX, id="a pattern a $ref reaches outside any keyword"),
])
def test_remote_serve_refuses_a_json_schema_it_cannot_check_within_bounds(client, monkeypatch, secret_backend, schema, code, reason, hint):
    monkeypatch.setenv("OPTICS_API_ALLOWED_HOSTS", f"127.0.0.1:{secret_backend.server_port}")
    api_data = _api_data(f"http://127.0.0.1:{secret_backend.server_port}")
    api_data["api"]["collections"]["internal"]["apis"]["fetch"]["expected_result"] = {"json_schema": schema}

    started = client.post("/v1/sessions/start", json={"driver_sources": ["appium"], "elements_sources": [], "api_data": api_data})
    session_id = _start_session(client)
    try:
        added = client.post(f"/v1/sessions/{session_id}/api", json=api_data)
        for refused in (started, added):
            detail = refused.json()["detail"]
            assert (refused.status_code, detail["code"], reason in detail["message"], hint in detail["hint"]) == (400, str(code), True, True)
        # Neither call stored the API, so the session has none to send.
        assert (_invoke(client, session_id).status_code, secret_backend.requests_seen) == (404, [])
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


def test_remote_serve_checks_a_response_against_a_json_schema_with_a_property_named_pattern(client, monkeypatch, secret_backend):
    monkeypatch.setenv("OPTICS_API_ALLOWED_HOSTS", f"127.0.0.1:{secret_backend.server_port}")
    api_data = _api_data(f"http://127.0.0.1:{secret_backend.server_port}")
    schema = {"type": "object", "properties": {"pattern": {"type": "string"}}}
    api_data["api"]["collections"]["internal"]["apis"]["fetch"]["expected_result"] = {"json_schema": schema}

    session_id = _start_session(client, api_data=api_data)
    try:
        assert (_invoke(client, session_id).status_code, len(secret_backend.requests_seen)) == (200, 1)
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


def test_remote_serve_refuses_redirect_from_allowed_host_to_private_target(client, monkeypatch, secret_backend):
    redirect_targets = [
        f"http://127.0.0.1:{secret_backend.server_port}/secret",
        f"//127.0.0.1:{secret_backend.server_port}/secret",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ]
    current_target = [redirect_targets[0]]
    redirector = _start_server(lambda _m, _p, _h: (302, (("Location", current_target[0]),), None))
    try:
        monkeypatch.setenv("OPTICS_API_ALLOWED_HOSTS", f"127.0.0.1:{redirector.server_port}")
        session_id = _start_session(client, api_data=_api_data(f"http://127.0.0.1:{redirector.server_port}", endpoint="/hop"))
        try:
            for target in redirect_targets:
                current_target[0] = target
                resp = _invoke(client, session_id)
                assert resp.status_code == 400, f"expected E0501 for redirect to {target}, got {resp.status_code}: {resp.text}"
                assert resp.json()["detail"]["code"] == str(Code.E0501)
            assert secret_backend.requests_seen == []
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")
    finally:
        redirector.shutdown()
        redirector.server_close()


def test_cross_origin_redirect_strips_credential_headers_and_cookies(client, monkeypatch):
    origin_b = _start_server(lambda _m, _p, _h: (200, (), {"reached": "origin_b"}))
    origin_a = _start_server(
        lambda _m, _p, _h: (
            302,
            (
                ("Location", f"http://127.0.0.1:{origin_b.server_port}/landing"),
                ("Set-Cookie", "session_cookie=top-secret-cookie; Path=/"),
            ),
            None,
        )
    )
    try:
        monkeypatch.setenv(
            "OPTICS_API_ALLOWED_HOSTS",
            f"127.0.0.1:{origin_a.server_port},127.0.0.1:{origin_b.server_port}",
        )
        headers = {
            "Authorization": "Bearer secret-bearer",
            "X-Api-Key": "secret-api-key",
            "X-Auth-Token": "secret-auth-token",
            "Cookie": "caller=secret",
            "X-Trace-Id": "trace-123",
        }
        session_id = _start_session(
            client,
            api_data=_api_data(f"http://127.0.0.1:{origin_a.server_port}", endpoint="/start", headers=headers),
        )
        try:
            resp = _invoke(client, session_id)
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["body"] == {"reached": "origin_b"}
            assert len(origin_a.requests_seen) == 1
            assert len(origin_b.requests_seen) == 1
            a_headers = origin_a.requests_seen[0][2]
            b_headers = origin_b.requests_seen[0][2]
            assert a_headers["authorization"] == "Bearer secret-bearer"
            assert a_headers["x-api-key"] == "secret-api-key"
            assert "authorization" not in b_headers
            assert "x-api-key" not in b_headers
            assert "x-auth-token" not in b_headers
            assert "cookie" not in b_headers
            assert b_headers["x-trace-id"] == "trace-123"
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")
    finally:
        origin_a.shutdown()
        origin_a.server_close()
        origin_b.shutdown()
        origin_b.server_close()


def test_same_origin_redirect_preserves_headers_and_cookies_and_honors_302_vs_307(client, monkeypatch):
    def responder(method, path, _headers):
        if path == "/login-302":
            return 302, (("Location", "/dashboard"), ("Set-Cookie", "sid=new-secret-cookie; Path=/")), None
        if path == "/login-307":
            return 307, (("Location", "/dashboard"),), None
        if path == "/logout":
            return 302, (("Location", "/dashboard"), ("Set-Cookie", "sid=; Max-Age=0; Path=/")), None
        return 200, (), {"method": method, "path": path}

    srv = _start_server(responder)
    try:
        monkeypatch.setenv("OPTICS_API_ALLOWED_HOSTS", f"127.0.0.1:{srv.server_port}")
        session_id = _start_session(
            client,
            api_data={
                "api": {
                    "collections": {
                        "internal": {
                            "name": "Internal",
                            "base_url": f"http://127.0.0.1:{srv.server_port}",
                            "apis": {
                                "r302": {
                                    "name": "R302",
                                    "endpoint": "/login-302",
                                    "request": {
                                        "method": "POST",
                                        "headers": {"X-Api-Key": "same-origin-key", "Cookie": "sid=old-cookie; theme=dark"},
                                        "timeout": 2,
                                    },
                                },
                                "logout": {
                                    "name": "Logout",
                                    "endpoint": "/logout",
                                    "request": {"method": "GET", "headers": {"Cookie": "sid=old-cookie; theme=dark"}, "timeout": 2},
                                },
                                "r307": {
                                    "name": "R307",
                                    "endpoint": "/login-307",
                                    "request": {"method": "POST", "headers": {"Cookie": "sid=kept-cookie"}, "body": {"k": "v"}, "timeout": 2},
                                },
                            },
                        }
                    }
                }
            },
        )
        try:
            resp = _invoke(client, session_id, "internal.r302")
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["body"] == {"method": "GET", "path": "/dashboard"}
            second_headers = srv.requests_seen[1][2]
            assert second_headers["x-api-key"] == "same-origin-key"
            assert second_headers.get("cookie") == "theme=dark; sid=new-secret-cookie"
            session = expose_api.session_manager.get_session(session_id)
            assert session is not None
            assert "new-secret-cookie" in session.elements.secrets

            resp307 = _invoke(client, session_id, "internal.r307")
            assert resp307.status_code == 200, resp307.text
            assert resp307.json()["data"]["body"] == {"method": "POST", "path": "/dashboard"}
            assert [headers.get("cookie") for _, _, headers in srv.requests_seen[2:]] == ["sid=kept-cookie", "sid=kept-cookie"]

            assert _invoke(client, session_id, "internal.logout").status_code == 200
            assert srv.requests_seen[-1][2].get("cookie") == "theme=dark"
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")
    finally:
        srv.shutdown()
        srv.server_close()


def test_remote_serve_pins_verified_ip_against_dns_rebinding(client, monkeypatch):
    lookups = []
    connected_targets = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        ip = "93.184.216.34" if len(lookups) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    def fake_create_connection(address, *args, **kwargs):
        connected_targets.append(address)
        raise OSError("stopped before real network")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(urllib3.util.connection, "create_connection", fake_create_connection)
    session_id = _start_session(client, api_data=_api_data("http://rebind.example:8080", endpoint="/check"))
    try:
        resp = _invoke(client, session_id)
        assert resp.status_code == 500
        assert resp.json()["detail"]["code"] == str(Code.E0401)
        assert lookups == ["rebind.example"]
        assert connected_targets == [("93.184.216.34", 8080)]
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


def test_redirect_loop_stops_after_max_redirects(client, monkeypatch):
    srv = _start_server(lambda _m, _p, _h: (302, (("Location", "/loop"),), None))
    try:
        monkeypatch.setenv("OPTICS_API_ALLOWED_HOSTS", f"127.0.0.1:{srv.server_port}")
        session_id = _start_session(client, api_data=_api_data(f"http://127.0.0.1:{srv.server_port}", endpoint="/loop"))
        try:
            resp = _invoke(client, session_id)
            assert resp.status_code == 500
            assert resp.json()["detail"]["code"] == str(Code.E0401)
            assert "exceeded 10 redirects" in resp.json()["detail"]["message"]
            assert len(srv.requests_seen) == 11
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")
    finally:
        srv.shutdown()
        srv.server_close()


def test_remote_serve_refuses_runtime_variable_endpoint_to_loopback(client, secret_backend):
    session_id = _start_session(
        client,
        api_data=_api_data("https://example.com", endpoint="${target_url}"),
    )
    try:
        session = expose_api.session_manager.get_session(session_id)
        assert session is not None
        session.elements.add_element("target_url", f"http://127.0.0.1:{secret_backend.server_port}/secret")
        resp = _invoke(client, session_id)
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == str(Code.E0501)
        assert secret_backend.requests_seen == []
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")


def test_stdio_local_session_can_still_call_loopback_api(monkeypatch, secret_backend):
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.delenv("OPTICS_API_ALLOWED_HOSTS", raising=False)
    _stub_driver_launch(monkeypatch)
    with TestClient(expose_api.app) as local_client:
        session_id = _start_session(local_client, api_data=_api_data(f"http://127.0.0.1:{secret_backend.server_port}"))
        try:
            resp = _invoke(local_client, session_id)
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["body"]["role"] == "instance-admin"
        finally:
            local_client.delete(f"/v1/sessions/{session_id}/stop")
