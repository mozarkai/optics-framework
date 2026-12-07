import json
import re
import socket
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from optics_framework.helper.execute import run_project

# Named secret by the test: a ${name} or an extract into a secret name.
PASSWORD = "hunter\\_two-secret"
USER_TOKEN = "pässwort-of-asha"
ENCODED_USER_TOKEN = "p%C3%A4sswort-of-asha"
TOKEN = "the-access-token"
SHORT_OTP = "482913"
NESTED = "the-nested\\refresh-value"
SESSION_TOKEN = "the-session-token-6"
# Two matches of one extract: the first names no secret, so it is one whole.
FALLBACK_TOKEN = "the-fallback-renewal-8"
KEYED_TOKEN = "the-keyed-renewal-9"
# The same two in a list inside the one object an extract matches: each item is still judged on its own.
LISTED_FALLBACK = "the-listed-fallback-10"
LISTED_TOKEN = "the-listed-renewal-11"
# Sent in a body the API file writes as JSON text.
TEXT_BODY_TOKEN = "the-text-body-refresh-7"
# As the text writes it, with the escaped slash JSON allows.
ESCAPED_SLASH_PASSWORD = "the-slashed\\/password-4"
# JSON sent under a text/plain Content-Type, as a beacon sends it.
BEACON_PASSWORD = "the-beacon-password-9"
# Guessed from a secret-looking key, so each mixes in a digit, as a credential does.
API_KEY = "the-api-key-2"
CLIENT_SECRET = "cs-written-in-the-file-3"
# Only letters, as some issuers make them: a credential after its scheme all the same.
BEARER = "thebearerinthefileonlyletters"
JWT = "the-json-web-token-5"
PIN = 12345678
OTP = 987654321
FORM_TOKEN = "the-form+encoded-token"
ENCODED_FORM_TOKEN = "the-form%2Bencoded-token"
FIRST_FORM_TOKEN = "the-first-of-2-tokens"
# Cookies.
COOKIE = "the-session-cookie"
REFUSED_COOKIE = "sid-from-another-domain"
QUOTED_COOKIE = "the-quoted-cookie"
FOLDED_COOKIE = "the-second-folded-cookie"
REQUEST_COOKIE = "the-cookie-the-test-sends"
# Masked by their name alone: too short or too plain to learn, or where no value is learned (a query, a form body).
HEADER_AUTH = "zq-71x"
QUERY_KEY = "the-query-key-6"
FORM_SECRET = "the-form-secret-7"
# In a URL query under a name that names no secret; a query row decodes its "+" to a space.
RELAY_TOKEN = "the+relay+token-12"
# Masked in the API's own record by the key it is under alone: plain words, so never learned.
PLAIN_PASSWORD = "letmein"
# A number that holds a secret's digits is not that secret, so it is written whole.
SERIAL = int(f"5{SHORT_OTP}5")
# Sent under a secret name, and echoed under keys that name none with the escapes PHP (\/) and Go (\u0026) write.
ECHOED_PASSWORD = "the/echoed&password-13"
# Matched exactly by a secret-named extract of a response whose status the definition does not expect.
CREATED_TOKEN = "the-created-token-14"
# Inside an object under a secret name whose own keys name no secret, as Keycloak's credentials are: never learned.
WRAPPED_PASSWORD = "the-wrapped-password-15"
SECRETS = (
    PASSWORD, USER_TOKEN, ENCODED_USER_TOKEN, TOKEN, SHORT_OTP, NESTED, SESSION_TOKEN, FALLBACK_TOKEN, KEYED_TOKEN, LISTED_FALLBACK, LISTED_TOKEN,
    TEXT_BODY_TOKEN, ESCAPED_SLASH_PASSWORD, BEACON_PASSWORD,
    API_KEY, CLIENT_SECRET, BEARER, JWT, str(PIN), str(OTP), FORM_TOKEN, ENCODED_FORM_TOKEN, FIRST_FORM_TOKEN,
    COOKIE, REFUSED_COOKIE, QUOTED_COOKIE, FOLDED_COOKIE, REQUEST_COOKIE, HEADER_AUTH, QUERY_KEY, FORM_SECRET, RELAY_TOKEN, RELAY_TOKEN.replace("+", " "),
    ECHOED_PASSWORD, CREATED_TOKEN, WRAPPED_PASSWORD,
)
# Masked by name alone, and too short or too plain to scan for as text: each is looked for as a whole word, and not as
# the digits of a longer number such as a duration.
BY_NAME_ONLY = re.compile(rf"(?<![\w.])(?:{PLAIN_PASSWORD}|4821|0042)(?![\w.])")
REJECTION = {"error": "invalid_client", "error_description": "Client authentication failed"}
# Replies sent as written: (status, Content-Type, body).
REPLIES = {
    "/echo": (200, "application/json", '{"echo": "the\\/echoed&password-13", "again": "the/echoed\\u0026password-13"}'),
    "/stream": (200, "application/x-ndjson", f'{{"seq": 1, "password": "{PLAIN_PASSWORD}"}}\n{{"otp_length": 6}}\n'),
    "/note": (200, "application/json", json.dumps("a note in one JSON string")),
    "/marked": (200, "application/json", json.dumps({"note": "@: a note marked secret"})),
    "/created": (201, "application/json", json.dumps({"data": {"value": CREATED_TOKEN}})),
}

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

    def _reply(self, payload: str, content_type: str = "application/json", cookies: tuple[str, ...] = (), status: int = 200) -> None:
        data = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path in REPLIES:
            self.server.received.append((self.path, dict(self.headers), raw))
            status, content_type, payload = REPLIES[self.path]
            self._reply(payload, content_type, status=status)
            return
        if self.path == "/grant":
            self.server.received.append((self.path, dict(self.headers), raw))
            # The duplicate key replaces the token, so the parsed body no longer holds it.
            self._reply(f'{{"granted": true, "note": "{TOKEN}", "note": "ok"}}')
            return
        body = json.loads(raw)
        self.server.received.append((self.path, dict(self.headers), body))
        if self.path == "/reject":
            self._reply(json.dumps(REJECTION), status=401)
            return
        answer = {
            "grant": TOKEN, "token_type": "Bearer", "remember": "true", "auth": {"id_token": JWT, "issued_at": "2026-12-02T10:00:00Z"}, "code": SHORT_OTP, "user": {"id": 7},
            "seen": BEARER, "renewal": {"value": NESTED}, "echo": QUOTED_COOKIE, "otp": OTP,
            "items": [{"key": "environment", "value": "production"}], "session": {"token": SESSION_TOKEN, "expires_in": 86400},
            "renewals": [{"value": FALLBACK_TOKEN}, {"token": KEYED_TOKEN, "expires_in": 7200}],
            "bundle": {"renewals": [{"value": LISTED_FALLBACK}, {"token": LISTED_TOKEN, "expires_in": 1800}]}, "serial": SERIAL,
            "token_expires_in": 3600, "otp_length": 6,
        }
        if self.path == "/renew":
            answer["password"] = PLAIN_PASSWORD
        self._reply(json.dumps(answer), cookies=(f"session={COOKIE}; Path=/", f"sid={REFUSED_COOKIE}; Domain=example.com", f'pref="{QUOTED_COOKIE}"; Path=/',
                                                       f"fold=the-first-folded-cookie; Expires=Wed, 21 Oct 2037 07:28:00 GMT, refold={FOLDED_COOKIE}; Path=/"))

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
                "headers": {"X-Api-Key": API_KEY, "Authorization": f"Bearer {BEARER}", "X-Session-Auth": HEADER_AUTH, "Cookie": f"session={REQUEST_COOKIE}",
                            "X-Request-Id": "req-42"},
                "body": {"user": "asha", "p": "${api_password}", "client_secret": CLIENT_SECRET, "token_type": "Bearer", "pin": PIN, "token_type_hint": "refresh_token",
                         "otp": 4821, "device_pin": "0042", "credentials": {"password": PLAIN_PASSWORD},
                         "client_credentials": [{"type": "password", "value": WRAPPED_PASSWORD}]},
            },
            "expected_result": {
                "expected_status": 200,
                "extract": {"result": "$", "access_token": "$.grant", "login_otp": "$.code", "refresh_token": "$.renewal", "session_token": "$.session", "backup_token": "$.renewals[*]", "renewal_token": "$.bundle"},
            },
        },
        "oauth": {"name": "OAuth", "endpoint": f"/oauth?client=optics&access_key={QUERY_KEY}&state=${{relay_token}}&debug=",
                  "request": {"method": "GET", "headers": {"Authorization": "Bearer ${access_token}"}}},
        # A stored response holds each secret JSON-escaped, and the request log prints the body escaped once more.
        "replay": {"name": "Replay", "endpoint": "/replay", "request": {"method": "POST", "body": {"previous": "${login_response}"}}},
        "renew": {"name": "Renew", "endpoint": "/renew", "request": {"method": "POST", "body": f'{{"refresh_token": "{TEXT_BODY_TOKEN}", "password": "{ESCAPED_SLASH_PASSWORD}"}}'}},
        "beacon": {"name": "Beacon", "endpoint": "/beacon",
                   "request": {"method": "POST", "headers": {"Content-Type": "text/plain"}, "body": json.dumps({"password": BEACON_PASSWORD})}},
        "grant": {"name": "Grant", "endpoint": "/grant", "request": {
            "method": "POST", "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            "body": f"grant_type=client_credentials&client_secret={FORM_SECRET}"}},
        "echo": {"name": "Echo", "endpoint": "/echo", "request": {"method": "POST", "body": {"password": "${echo_password}"}}},
        "stream": {"name": "Stream", "endpoint": "/stream", "request": {
            "method": "POST", "headers": {"Content-Type": "application/x-ndjson"}, "body": f'{{"user": "asha", "password": "{PLAIN_PASSWORD}"}}\n{{"pin": "0042"}}'}},
        "note": {"name": "Note", "endpoint": "/note", "request": {"method": "POST", "body": {"n": 1}}},
        "marked": {"name": "Marked", "endpoint": "/marked", "request": {"method": "POST", "body": {"n": 2}}},
        # A status the definition does not expect: the step fails, and api_details.log shows the body it got.
        "reject": {"name": "Reject", "endpoint": "/reject", "request": {"method": "POST", "body": {"client": "optics"}},
                   "expected_result": {"expected_status": 200, "extract": {"auth_token": "$"}}},
        "created": {"name": "Created", "endpoint": "/created", "request": {"method": "POST", "body": {"client": "optics"}},
                    "expected_result": {"expected_status": 200, "extract": {"auth_token": "$.data.value"}}},
    }
    collection = {"name": "Demo", "base_url": f"http://127.0.0.1:{port}", "apis": apis}
    # A call that cannot connect: its error names the URL as requests encoded it.
    gone = {"name": "Old host", "base_url": f"http://127.0.0.1:{_closed_port()}",
            "apis": {"profile": {"name": "Profile", "endpoint": "/users/${user_token}/profile", "request": {"method": "GET"}}}}
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"demo": collection, "gone": gone}}}))
    (tmp_path / "elements.csv").write_text(f"Element_Name,Element_ID\napi_password,{PASSWORD}\nuser_token,{USER_TOKEN}\nrelay_token,{RELAY_TOKEN}\necho_password,{ECHOED_PASSWORD}\n", encoding="utf-8")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "Sign In,Invoke API,demo.login,store_as=login_response\n"
        "Sign In,Invoke API,demo.oauth,store_as=oauth_response\n"
        "Sign In,Invoke API,demo.replay\n"
        "Sign In,Invoke API,demo.renew\n"
        "Sign In,Invoke API,demo.beacon\n"
        "Sign In,Invoke API,demo.grant\n"
        "Sign In,Invoke API,demo.echo\n"
        "Sign In,Invoke API,demo.stream\n"
        "Sign In,Invoke API,demo.note\n"
        "Sign In,Invoke API,demo.marked\n"
        "Read Profile,Invoke API,gone.profile\n"
        "Reject,Invoke API,demo.reject\n"
        "Create,Invoke API,demo.created\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Sign In\nOld host,Read Profile\nRejected,Reject\nCreated,Create\n")


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_what_an_api_call_learns_as_a_secret_stays_out_of_every_log_and_report(tmp_path, backend):
    _project(tmp_path, backend.server_port)

    run_project(str(tmp_path), use_printer=False)

    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    failures = {case.get("name"): case.find("failure") for case in suite.findall("testcase")}
    assert {name: None if failure is None else failure.get("code") for name, failure in failures.items()} == {
        "Sign in": None, "Old host": "E0401", "Rejected": "E0410", "Created": "E0410"}

    (login_path, login_headers, login_body), (oauth_path, oauth_headers, _), (replay_path, _, replay_body), (_, _, renew_body), (_, _, beacon_body), (grant_path, _, grant_body) = backend.received[:6]
    assert (login_path, login_headers["X-Api-Key"], login_headers["Authorization"], login_headers["X-Session-Auth"], login_body) == (
        "/login", API_KEY, f"Bearer {BEARER}", HEADER_AUTH,
        {"user": "asha", "p": PASSWORD, "client_secret": CLIENT_SECRET, "token_type": "Bearer", "pin": PIN, "token_type_hint": "refresh_token",
         "otp": 4821, "device_pin": "0042", "credentials": {"password": PLAIN_PASSWORD}, "client_credentials": [{"type": "password", "value": WRAPPED_PASSWORD}]})
    assert (oauth_path, oauth_headers["Authorization"]) == (f"/oauth?client=optics&access_key={QUERY_KEY}&state={RELAY_TOKEN}&debug=", f"Bearer {TOKEN}")
    assert (replay_path, json.loads(replay_body["previous"])["body"]["renewal"]) == ("/replay", {"value": NESTED})
    assert (renew_body, beacon_body) == ({"refresh_token": TEXT_BODY_TOKEN, "password": "the-slashed/password-4"}, {"password": BEACON_PASSWORD})
    assert (grant_path, grant_body) == ("/grant", f"grant_type=client_credentials&client_secret={FORM_SECRET}")
    assert [path for path, _, _ in backend.received[6:]] == ["/echo", "/stream", "/note", "/marked", "/reject", "/created"]
    written = {
        # SERIAL holds SHORT_OTP's digits and is written whole by design, so the scan drops it before looking for SHORT_OTP.
        path.name: path.read_text(errors="replace").replace(str(SERIAL), "")
        for path in (tmp_path / "execution_output").rglob("*") if path.is_file()
    }
    assert {"internal_logs.log", "junit_output.xml", "api_details.log", "api_details.har"} <= written.keys()
    # A log line or an event may print a secret escaped, once or more, so each part between backslashes counts.
    parts = {part for secret in SECRETS for part in secret.split("\\")}
    assert {(name, part) for name, text in written.items() for part in parts if part in text} == set()
    assert {(name, found) for name, text in written.items() for found in BY_NAME_ONLY.findall(text)} == set()
    logs = written["internal_logs.log"].replace("\\", "")
    assert '"grant": "****", "token_type": "Bearer", "remember": "true"' in logs
    # Words under a secret-looking key, and a value under a secret-looking parent, stay readable.
    assert '"token_type_hint": "refresh_token"' in logs
    assert '"key": "environment"' in logs
    assert '"issued_at": "2026-12-02T10:00:00Z"' in logs
    # An object under a secret-named extract that names its secrets: only those are, the rest stays readable.
    assert '"expires_in": 86400' in logs
    assert '"expires_in": 7200' in logs
    assert '"expires_in": 1800' in logs

    # The API's own record stays JSON that names what is not secret, and the HAR stays a HAR.
    api_files = (tmp_path / "execution_output" / "api_details.log").read_text(), (tmp_path / "execution_output" / "api_details.har").read_text()
    records = {urlparse(record["url"]).path: record for record in map(json.loads, api_files[0].splitlines())}
    entries = {urlparse(entry["request"]["url"]).path: entry for entry in json.loads(api_files[1])["log"]["entries"]}
    login, oauth, grant = records["/login"], records["/oauth"], records["/grant"]
    assert {name: login["headers"][name] for name in ("Authorization", "Cookie", "X-Session-Auth", "X-Request-Id")} == {
        "Authorization": "****", "Cookie": "****", "X-Session-Auth": "****", "X-Request-Id": "req-42"}
    # In JSON, a value under a secret-named key is masked however short or plain, but words under token, key or auth stay.
    sent, har_sent = json.loads(login["body"]), json.loads(entries["/login"]["request"]["postData"]["text"])
    assert sent == har_sent
    assert {name: sent[name] for name in ("token_type", "token_type_hint", "pin", "otp", "device_pin", "credentials", "client_credentials")} == {
        "token_type": "Bearer", "token_type_hint": "refresh_token", "pin": "****", "otp": "****", "device_pin": "****", "credentials": {"password": "****"},
        "client_credentials": [{"type": "****", "value": "****"}]}
    received = login["response_body"]
    assert received == json.loads(entries["/login"]["response"]["content"]["text"])
    # A name whose last words describe the secret (its expiry, its length) keeps its value readable.
    assert {name: received[name] for name in ("grant", "token_type", "otp", "items", "serial", "token_expires_in", "otp_length")} == {
        "grant": "****", "token_type": "Bearer", "otp": "****", "items": [{"key": "environment", "value": "production"}], "serial": SERIAL,
        "token_expires_in": 3600, "otp_length": 6}
    assert records["/renew"]["response_body"]["password"] == "****"
    assert [PLAIN_PASSWORD in text for text in api_files] == [False, False]
    assert (oauth["url"], oauth["response_body"]) == (
        f"http://127.0.0.1:{backend.server_port}/oauth?client=optics&access_key=****&state=****&debug=", "access_token=****&access_token=****&scope=repo")
    assert entries["/oauth"]["request"]["queryString"] == [
        {"name": "client", "value": "optics"}, {"name": "access_key", "value": "****"}, {"name": "state", "value": "****"}, {"name": "debug", "value": ""}]
    assert (grant["body"], entries["/grant"]["request"]["postData"]["text"]) == ("grant_type=client_credentials&client_secret=****",) * 2
    assert (grant["response_body"], json.loads(entries["/grant"]["response"]["content"]["text"])) == ({"granted": True, "note": "ok"},) * 2
    # A broad extract of a rejected response learns only what its own keys name secret, so its body stays readable.
    assert records["/reject"]["response_body"] == REJECTION
    # A secret the server escapes its own way is found in what the JSON decodes to.
    assert records["/echo"]["response_body"] == json.loads(entries["/echo"]["response"]["content"]["text"]) == {"echo": "****", "again": "****"}
    # One JSON text per record is masked by name record by record.
    assert (records["/stream"]["body"], entries["/stream"]["response"]["content"]["text"]) == (
        '{"user": "asha", "password": "****"}\n{"pin": "****"}', '{"seq": 1, "password": "****"}\n{"otp_length": 6}\n')
    # A JSON string is a value in the record and its own text in the HAR.
    assert (records["/note"]["response_body"], entries["/note"]["response"]["content"]["text"]) == ("a note in one JSON string", '"a note in one JSON string"')
    # A value marked secret is masked whole, whatever follows the mark.
    assert records["/marked"]["response_body"] == json.loads(entries["/marked"]["response"]["content"]["text"]) == {"note": "@:****"}
    # A text or a number the extract matches exactly is masked whatever the status.
    assert records["/created"]["response_body"] == {"data": {"value": "****"}}
