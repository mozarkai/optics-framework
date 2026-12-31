import json
import re
import socket
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote_plus, urlparse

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
# An object whose keys only describe its secret (token_type) names none, so its value is the secret.
TYPED_TOKEN = "the-typed-renewal-12"
# After an auth scheme a value is a credential, even under a key that only describes one.
TYPED_SCHEME = "the-scheme-token-13"
# Its secret-named keys hold no text, so the object is a secret whole, as one that names none.
CLEARED_TOKEN = "the-cleared-renewal-14"
# Beside a key that names another secret, so each of the two is one.
PAIRED_TOKEN = "the-paired-renewal-15"
PAIRED_PASSWORD = "orchid lantern river"
# Beside a passphrase, under a key that does not name a secret.
RECOVERY_CODE = "the-recovery-code-16"
RECOVERY_PASSPHRASE = "velvet harbour candle"
# Sent in a body the API file writes as JSON text.
TEXT_BODY_TOKEN = "the-text-body-refresh-7"
# As the text writes it, with the escaped slash JSON allows.
ESCAPED_SLASH_PASSWORD = "the-slashed\\/password-4"
# JSON sent under a text/plain Content-Type, as a beacon sends it.
BEACON_PASSWORD = "the-beacon-password-9"
# Sent in a form body, so it is only learned from the decoded field.
FORM_PASSWORD = "the-form-pass+word-5"
ENCODED_FORM_PASSWORD = quote_plus(FORM_PASSWORD)
# Only words: a credential all the same under a key that names only one, or a list of them.
WORDS_PASSWORD = "secret_sauce"
LISTED_WORDS_PASSWORD = "Sunshine-Meadow"
PASSPHRASE = "correct horse battery staple"
# Guessed from a secret-looking key, so each mixes in a digit, as a credential does.
API_KEY = "the-api-key-2"
CLIENT_SECRET = "cs-written-in-the-file-3"
# Each holds a ${q}, which the file writes escaped, and is masked whole, measured as sent: the short one is a
# credential only with its ${q}.
BRACED_PASSWORD = "Xk9${q}7Lm2pZ"
SHORT_BRACED_PASSWORD = "Xk9${q}7L"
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
SECRETS = (
    PASSWORD, USER_TOKEN, ENCODED_USER_TOKEN, TOKEN, SHORT_OTP, NESTED, SESSION_TOKEN, FALLBACK_TOKEN, KEYED_TOKEN, LISTED_FALLBACK, LISTED_TOKEN,
    TYPED_TOKEN, TYPED_SCHEME, CLEARED_TOKEN, TEXT_BODY_TOKEN, ESCAPED_SLASH_PASSWORD, BEACON_PASSWORD, FORM_PASSWORD, ENCODED_FORM_PASSWORD, API_KEY,
    CLIENT_SECRET, BRACED_PASSWORD, SHORT_BRACED_PASSWORD, BEARER, JWT, str(PIN), str(OTP), FORM_TOKEN, ENCODED_FORM_TOKEN, FIRST_FORM_TOKEN, COOKIE,
    REFUSED_COOKIE, QUOTED_COOKIE, FOLDED_COOKIE, WORDS_PASSWORD, LISTED_WORDS_PASSWORD, PASSPHRASE,
    PAIRED_TOKEN, PAIRED_PASSWORD, RECOVERY_CODE, RECOVERY_PASSPHRASE,
)


def _leaked(part: str, text: str) -> bool:
    """Whether ``text`` shows ``part``; digits count only as a whole number, since timestamps, durations and ids also
    hold digits and can hold the same run by chance."""
    if not part.isdigit():
        return part in text
    return re.search(rf"(?<![\d.]){part}(?!\d)", text) is not None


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
_FORM = "application/x-www-form-urlencoded"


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
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = parse_qs(raw.decode()) if self.headers["Content-Type"] == _FORM else json.loads(raw)
        self.server.received.append((self.path, dict(self.headers), body))
        answer = {
            "grant": TOKEN, "token_type": "Bearer", "remember": "true", "auth": {"id_token": JWT, "issued_at": "2026-12-02T10:00:00Z"}, "code": SHORT_OTP, "user": {"id": 7},
            "seen": BEARER, "renewal": {"value": NESTED}, "echo": QUOTED_COOKIE, "otp": OTP,
            "items": [{"key": "environment", "value": "production"}], "session": {"token": SESSION_TOKEN, "expires_in": 86400},
            "renewals": [{"value": FALLBACK_TOKEN}, {"token": KEYED_TOKEN, "expires_in": 7200}],
            "bundle": {"renewals": [{"value": LISTED_FALLBACK}, {"token": LISTED_TOKEN, "expires_in": 1800}]},
            "typed": {"value": TYPED_TOKEN, "token_type": "Bearer"}, "refresh_token_expires_at": "2026-12-03T10:00:00Z",
            "auth_type": f"Bearer {TYPED_SCHEME}", "cleared": {"refresh_token": None, "password_expired": False, "value": CLEARED_TOKEN},
            "paired": {"value": PAIRED_TOKEN, "password": PAIRED_PASSWORD, "expires_in": 5400},
            "recovery": {"recovery_code": RECOVERY_CODE, "passphrase": RECOVERY_PASSPHRASE},
            "refresh_token_template": body.get("refresh_token_template"),
            "session_token_template": parse_qs(urlparse(self.path).query).get("template", [None])[0],
        }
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
            "endpoint": "/login?template=$${session_token}",
            "request": {
                "method": "POST",
                "headers": {"X-Api-Key": API_KEY, "Authorization": f"Bearer {BEARER}", "Cookie": 'template="$${refresh_token}"'},
                "body": {"user": "asha", "p": "${api_password}", "client_secret": CLIENT_SECRET, "token_type": "Bearer", "pin": PIN, "token_type_hint": "refresh_token",
                         "refresh_token_template": "$${refresh_token}", "new_password": BRACED_PASSWORD.replace("${", "$${"),
                         "old_password": SHORT_BRACED_PASSWORD.replace("${", "$${"), "password": WORDS_PASSWORD,
                         "used_passwords": [LISTED_WORDS_PASSWORD], "passphrase": PASSPHRASE},
            },
            "expected_result": {
                "expected_status": 200,
                "extract": {"result": "$", "access_token": "$.grant", "login_otp": "$.code", "refresh_token": "$.renewal", "session_token": "$.session", "backup_token": "$.renewals[*]", "renewal_token": "$.bundle", "typed_token": "$.typed", "cleared_token": "$.cleared", "paired_token": "$.paired", "recovery_secret": "$.recovery"},
            },
        },
        "oauth": {"name": "OAuth", "endpoint": "/oauth", "request": {"method": "GET", "headers": {"Authorization": "Bearer ${access_token}"}}},
        # A stored response holds each secret JSON-escaped, and the request log prints the body escaped once more.
        "replay": {"name": "Replay", "endpoint": "/replay", "request": {"method": "POST", "body": {"previous": "${login_response}"}}},
        # Escaped names after an auth scheme, and inside JSON text that escapes a slash, are templates, not credentials.
        "template": {"name": "Template", "endpoint": "/template", "request": {"method": "POST", "headers": {"X-Session-Token": "Bearer $${session_token}"},
                                                                                "body": '{"note_token": "$${refresh\\/path}"}'}},
        "renew": {"name": "Renew", "endpoint": "/renew", "request": {"method": "POST", "body": f'{{"refresh_token": "{TEXT_BODY_TOKEN}", "password": "{ESCAPED_SLASH_PASSWORD}"}}'}},
        "beacon": {"name": "Beacon", "endpoint": "/beacon",
                   "request": {"method": "POST", "headers": {"Content-Type": "text/plain"}, "body": json.dumps({"password": BEACON_PASSWORD})}},
        "signup": {"name": "Sign up", "endpoint": "/signup",
                   "request": {"method": "POST", "headers": {"Content-Type": _FORM}, "body": f"user=asha&password={ENCODED_FORM_PASSWORD}"}},
    }
    collection = {"name": "Demo", "base_url": f"http://127.0.0.1:{port}", "apis": apis}
    # A call that cannot connect: its error names the URL as requests encoded it.
    gone = {"name": "Old host", "base_url": f"http://127.0.0.1:{_closed_port()}",
            "apis": {"profile": {"name": "Profile", "endpoint": "/users/${user_token}/profile", "request": {"method": "GET"}}}}
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"demo": collection, "gone": gone}}}))
    (tmp_path / "elements.csv").write_text(f"Element_Name,Element_ID\napi_password,{PASSWORD}\nuser_token,{USER_TOKEN}\n", encoding="utf-8")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "Sign In,Invoke API,demo.login,store_as=login_response\n"
        "Sign In,Invoke API,demo.oauth,store_as=oauth_response\n"
        "Sign In,Invoke API,demo.replay\n"
        "Sign In,Invoke API,demo.template\n"
        "Sign In,Invoke API,demo.renew\n"
        "Sign In,Invoke API,demo.beacon\n"
        "Sign In,Invoke API,demo.signup\n"
        "Read Profile,Invoke API,gone.profile\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Sign In\nOld host,Read Profile\n")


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
    assert {name: None if failure is None else failure.get("code") for name, failure in failures.items()} == {"Sign in": None, "Old host": "E0401"}

    (login_path, login_headers, login_body), (oauth_path, oauth_headers, _), (replay_path, _, replay_body), (_, template_headers, template_body), (_, _, renew_body), (_, _, beacon_body), (_, _, signup_body) = backend.received
    assert (login_path, login_headers["X-Api-Key"], login_headers["Authorization"], login_body) == (
        "/login?template=$%7Bsession_token%7D", API_KEY, f"Bearer {BEARER}", {"user": "asha", "p": PASSWORD, "client_secret": CLIENT_SECRET, "token_type": "Bearer", "pin": PIN, "token_type_hint": "refresh_token",
                                                "refresh_token_template": "${refresh_token}", "new_password": BRACED_PASSWORD,
                                                "old_password": SHORT_BRACED_PASSWORD, "password": WORDS_PASSWORD,
                                                "used_passwords": [LISTED_WORDS_PASSWORD], "passphrase": PASSPHRASE})
    assert (oauth_path, oauth_headers["Authorization"]) == ("/oauth", f"Bearer {TOKEN}")
    assert (replay_path, json.loads(replay_body["previous"])["body"]["renewal"]) == ("/replay", {"value": NESTED})
    assert (template_headers["X-Session-Token"], template_body) == ("Bearer ${session_token}", {"note_token": "${refresh/path}"})
    assert (renew_body, beacon_body) == ({"refresh_token": TEXT_BODY_TOKEN, "password": "the-slashed/password-4"}, {"password": BEACON_PASSWORD})
    assert signup_body == {"user": ["asha"], "password": [FORM_PASSWORD]}
    # api_details.log and api_details.har are masked by #1005; every other file a run writes is checked here.
    written = {
        path.name: path.read_text(errors="replace")
        for path in (tmp_path / "execution_output").rglob("*")
        if path.is_file() and not path.name.startswith("api_details.")
    }
    assert {"internal_logs.log", "junit_output.xml"} <= written.keys()
    # A log line or an event may print a secret escaped, once or more, so each part between backslashes counts.
    parts = {part for secret in SECRETS for part in secret.split("\\")}
    assert {(name, part) for name, text in written.items() for part in parts if _leaked(part, text)} == set()
    logs = written["internal_logs.log"].replace("\\", "")
    assert '"grant": "****", "token_type": "Bearer", "remember": "true"' in logs
    # Words and an escaped ${name} under a secret-looking key, also echoed from the body or the endpoint or sent quoted
    # in a cookie, and a value under a secret-looking parent, stay readable.
    assert "'token_type_hint': 'refresh_token', 'refresh_token_template': '${refresh_token}'" in logs
    assert '"key": "environment"' in logs
    assert '"refresh_token_template": "${refresh_token}"' in logs
    assert '"session_token_template": "${session_token}"' in logs
    assert "'X-Session-Token': 'Bearer ${session_token}'" in logs
    assert "'note_token': '${refresh/path}'" in logs
    assert '"issued_at": "2026-12-02T10:00:00Z"' in logs
    # An object under a secret-named extract that names its secrets: only those are, the rest stays readable.
    assert '"expires_in": 86400' in logs
    assert '"expires_in": 7200' in logs
    assert '"expires_in": 1800' in logs
    assert '"expires_in": 5400' in logs
    assert '"typed": {"value": "****", "token_type": "Bearer"}' in logs
    # A key that only describes a secret is not one to guess from.
    assert '"refresh_token_expires_at": "2026-12-03T10:00:00Z"' in logs
