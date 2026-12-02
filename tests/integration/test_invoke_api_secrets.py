import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.helper.execute import run_project

PASSWORD = "hunter\\_two-secret"
API_KEY = "the-api-key-value"
TOKEN = "the-access-token"
JWT = "the-json-web-token"
COOKIE = "the-session-cookie"
REFUSED_COOKIE = "sid-from-another-domain"
QUOTED_COOKIE = "the-quoted-cookie"
FORM_TOKEN = "the-form+encoded-token"
ENCODED_FORM_TOKEN = "the-form%2Bencoded-token"
FIRST_FORM_TOKEN = "the-first-of-two-tokens"
CLIENT_SECRET = "cs-written-in-the-file"
BEARER = "the-bearer-in-the-file"
NESTED = "the-nested\\refresh-value"
SECRETS = (PASSWORD, API_KEY, TOKEN, JWT, COOKIE, REFUSED_COOKIE, QUOTED_COOKIE, FORM_TOKEN, ENCODED_FORM_TOKEN, FIRST_FORM_TOKEN, CLIENT_SECRET, BEARER, NESTED)

_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
file_log: true
json_log: true
log_level: DEBUG
"""


class _Server(ThreadingHTTPServer):
    received: list[tuple[str, dict[str, str], dict]]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def _reply(self, payload: str, content_type: str = "application/json", cookies: tuple[str, ...] = ()) -> None:
        data = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append((self.path, dict(self.headers), body))
        answer = {
            "grant": TOKEN, "token_type": "Bearer", "remember": "true", "auth": {"jwt": JWT}, "user": {"id": 7},
            "seen": BEARER, "renewal": {"value": NESTED}, "echo": QUOTED_COOKIE,
        }
        self._reply(json.dumps(answer), cookies=(f"session={COOKIE}; Path=/", f"sid={REFUSED_COOKIE}; Domain=example.com", f'pref="{QUOTED_COOKIE}"; Path=/'))

    def do_GET(self):
        self.server.received.append((self.path, dict(self.headers), {}))
        self._reply(f"access_token={ENCODED_FORM_TOKEN}&access_token={FIRST_FORM_TOKEN}&scope=repo", "Application/X-WWW-Form-Urlencoded")

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = _Server(("127.0.0.1", 0), _Backend)
    server.received = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()


def _project(tmp_path, port: int) -> None:
    apis = {
        "login": {
            "name": "Sign in",
            "endpoint": "/login",
            "request": {
                "method": "POST",
                "headers": {"X-Api-Key": API_KEY, "Authorization": f"Bearer {BEARER}"},
                "body": {"user": "asha", "p": "${api_password}", "client_secret": CLIENT_SECRET, "token_type": "Bearer"},
            },
            "expected_result": {
                "expected_status": 200,
                "extract": {"result": "$", "access_token": "$.grant", "refresh_token": "$.renewal", "remember_token": "$.remember"},
            },
        },
        "oauth": {"name": "OAuth", "endpoint": "/oauth", "request": {"method": "GET", "headers": {"Authorization": "Bearer ${access_token}"}}},
    }
    collection = {"name": "Demo", "base_url": f"http://127.0.0.1:{port}", "apis": apis}
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"demo": collection}}}))
    (tmp_path / "elements.csv").write_text(f"Element_Name,Element_ID\napi_password,{PASSWORD}\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "Sign In,Invoke API,demo.login,store_as=login_response\n"
        "Sign In,Invoke API,demo.oauth,store_as=oauth_response\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Sign In\n")


def test_what_an_api_call_learns_as_a_secret_stays_out_of_every_log_and_report(tmp_path, backend):
    _project(tmp_path, backend.server_port)

    assert run_project(str(tmp_path), use_printer=False) is True

    (login_path, login_headers, login_body), (oauth_path, oauth_headers, _) = backend.received
    assert (login_path, login_headers["X-Api-Key"], login_headers["Authorization"], login_body) == (
        "/login", API_KEY, f"Bearer {BEARER}", {"user": "asha", "p": PASSWORD, "client_secret": CLIENT_SECRET, "token_type": "Bearer"})
    assert (oauth_path, oauth_headers["Authorization"]) == ("/oauth", f"Bearer {TOKEN}")
    # api_details.log and api_details.har are masked by #1005; every other file a run writes is checked here.
    written = {
        path.name: path.read_text(errors="replace")
        for path in (tmp_path / "execution_output").rglob("*")
        if path.is_file() and not path.name.startswith("api_details.")
    }
    assert {"internal_logs.log", "junit_output.xml"} <= written.keys()
    # A log line or an event may print a secret escaped, once or more, so each part between backslashes counts.
    parts = {part for secret in SECRETS for part in secret.split("\\")}
    assert {name: part for name, text in written.items() for part in parts if part in text} == {}
    stored = written["internal_logs.log"].replace("\\", "")
    assert '"grant": "****", "token_type": "Bearer", "remember": "true"' in stored
