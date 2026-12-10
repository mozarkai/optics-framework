"""Journeys of `optics serve` processes that share their sessions through one store, driving a real Chrome."""

import contextlib
import functools
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

pytestmark = pytest.mark.black_box

FIXTURE = Path(__file__).parent / "web_fixture"
OPTICS = shutil.which("optics", path=str(Path(sys.executable).parent))
LEASE_S = 2
# On Windows SIGTERM kills outright; uvicorn shuts down cleanly on Ctrl+Break, which reaches only a process group of its own.
GRACEFUL = signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
OWN_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
WAIT_S = 60


@pytest.fixture(scope="module")
def site():
    """The fixture site over http: a remote session may not open file: URLs."""
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(FIXTURE))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


class Server:
    """One `optics serve` process."""

    def __init__(self, store: Path, *extra: str, **settings: str):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        # The WebDriver server and the site listen on loopback, which a remote caller reaches only when allowed.
        env = {
            **os.environ, "OPTICS_SESSION_LEASE_S": str(LEASE_S),
            "OPTICS_DRIVER_ALLOWED_HOSTS": "127.0.0.1", "OPTICS_BROWSER_ALLOWED_HOSTS": "127.0.0.1",
        }
        env.pop("OPTICS_API_TOKEN", None)
        env.pop("OPTICS_API_TOKENS", None)
        env.update(settings)
        # A session of its own on POSIX, so kill() reaches the workers of --workers too.
        self.process = subprocess.Popen(
            [OPTICS, "serve", "--port", str(self.port), "--session-store", str(store), *extra],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=OWN_GROUP,
            start_new_session=sys.platform != "win32",
        )
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=WAIT_S)
        try:
            self._wait_until_up()
        except BaseException:
            self.kill()
            self.http.close()
            raise

    def _wait_until_up(self) -> None:
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "optics serve exited while starting"
            with contextlib.suppress(httpx.TransportError):
                if self.http.get("/health").status_code == 200:
                    return
            time.sleep(0.2)
        raise AssertionError("optics serve did not start")

    def start(self, chromedriver: str, page: str) -> str:
        driver = {"selenium": {"url": chromedriver, "capabilities": {
            "browserName": "chrome", "browserURL": page, "goog:chromeOptions": {"args": ["--headless=new"]},
        }}}
        response = self.http.post("/v1/sessions/start", json={
            "driver_sources": [driver], "elements_sources": ["selenium_find_element", "selenium_page_source"],
        })
        assert response.status_code == 200, response.text
        return response.json()["session_id"]

    def run(self, session_id: str, keyword: str, *params: str) -> httpx.Response:
        return self.http.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword, "params": list(params)})

    def stop(self) -> None:
        """Stop as an orchestrator stops a server: ask it to shut down, then wait until it has."""
        self.process.send_signal(GRACEFUL)
        self.process.wait(timeout=30)

    def kill(self) -> None:
        if sys.platform == "win32":
            # optics.exe is a launcher: killing it alone leaves the server it started running.
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.process.pid)], capture_output=True, check=False)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=30)


@pytest.fixture
def servers(tmp_path):
    started: list[Server] = []

    def serve(*extra: str, **settings: str) -> Server:
        server = Server(tmp_path / "sessions.db", *extra, **settings)
        started.append(server)
        return server

    yield serve
    for server in started:
        if server.process.poll() is None:
            server.kill()


def _send_and_crash_while_it_runs(server: Server, session_id: str, *step: str) -> None:
    """Send a step, wait until the session's events say it runs, then kill the server mid-step."""
    _send_while_it_runs(server, session_id, *step)
    server.kill()


def _send_while_it_runs(server: Server, session_id: str, *step: str) -> None:
    """Send a step in the background and return once the session's events say it runs."""
    replies: list[httpx.Response] = []

    def send() -> None:
        with contextlib.suppress(httpx.TransportError):
            replies.append(server.run(session_id, *step))

    threading.Thread(target=send, daemon=True).start()
    deadline = time.monotonic() + WAIT_S
    with server.http.stream("GET", f"/v1/sessions/{session_id}/events") as events:
        # The stream sends a heartbeat every 15 s, so the deadline is checked even when no event comes.
        for line in events.iter_lines():
            if f"Starting keyword: {step[0]}" in line:
                return
            if time.monotonic() > deadline:
                break
    raise AssertionError(f"{step[0]} never started; the step's reply: {replies[0].text if replies else None}")


class Relay:
    """A TCP relay to the WebDriver server, which the test takes down and brings back on the same port."""

    def __init__(self, target: str):
        self.target = (urlsplit(target).hostname, urlsplit(target).port)
        self.listener: socket.socket | None = None
        self.links: list[socket.socket] = []
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}{urlsplit(target).path}"

    def up(self) -> None:
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen()
        threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def down(self) -> None:
        for link in [self.listener, *self.links]:
            with contextlib.suppress(OSError):
                # On Linux, close alone leaves a thread blocked in accept() taking connections; shutdown wakes it.
                link.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                link.close()
        self.links.clear()

    def _accept(self, listener: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = listener.accept()
                upstream = socket.create_connection(self.target)
                self.links += [client, upstream]
                for source, sink in ((client, upstream), (upstream, client)):
                    threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_WR)


def _wait_for_page_text(chromedriver: str, webdriver_id: str, text: str) -> None:
    """Read the page straight from chromedriver until the fixture's echo of the fields shows ``text``."""
    script = {"script": "return document.getElementById('typed').textContent", "args": []}
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if httpx.post(f"{chromedriver}/session/{webdriver_id}/execute/sync", json=script, timeout=10).json()["value"] == text:
            return
        time.sleep(0.05)
    raise AssertionError(f"the page never showed {text!r}")


def _browser_session_alive(chromedriver: str, webdriver_id: str) -> bool:
    return httpx.get(f"{chromedriver}/session/{webdriver_id}/url", timeout=10).status_code == 200


def test_a_session_moves_between_servers_and_survives_a_restart_and_a_crash(servers, server_url, site):
    a, b = servers(), servers()
    session = a.start(server_url, f"{site}/fields.html")
    assert a.run(session, "Enter Text", "css=input[aria-label^='First']", "Ada").status_code == 200
    assert a.run(session, "Evaluate", "${answer}", "6 * 7").status_code == 200
    browser = a.run(session, "Get Driver Session Id").json()["data"]["result"]

    a.stop()
    assert _browser_session_alive(server_url, browser), "stopping a server must not end the sessions another can take up"

    assert b.run(session, "Get Driver Session Id").json()["data"]["result"] == browser
    assert b.run(session, "Get Text", "css=#typed").json()["data"]["result"] == "/Ada/"
    assert b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["answer"] == ["42"]
    refused = b.run(session, "Launch Other App", "file:///etc/hosts")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "E0501"), "a taken-up session is still a remote caller's"

    _send_and_crash_while_it_runs(b, session, "Sleep", "60")
    restarted = servers()
    taken_up = restarted.run(session, "Enter Text", "css=input[aria-label^='Last']", "Lovelace")
    assert taken_up.status_code == 200, "a crashed server holds the session only until its lease runs out"
    assert restarted.run(session, "Get Text", "css=#typed").json()["data"]["result"] == "/Ada/Lovelace"
    assert restarted.run(session, "Get Driver Session Id").json()["data"]["result"] == browser

    assert restarted.http.delete(f"/v1/sessions/{session}/stop").status_code == 200
    assert not _browser_session_alive(server_url, browser)
    assert restarted.http.get(f"/v1/sessions/{session}/variables").status_code == 404


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="pausing a process needs SIGSTOP")
def test_a_server_that_wakes_up_after_losing_its_lease_changes_nothing(servers, server_url, site):
    a, b = servers(), servers()
    session = a.start(server_url, f"{site}/fields.html")
    browser = a.run(session, "Get Driver Session Id").json()["data"]["result"]
    hold = (
        "module_name,module_step,param_1,param_2\n"
        "Hold,Evaluate,${stale},0\n"
        "Hold,Enter Text,css=input[aria-label^='First'],held\n"
        "Hold,Sleep,5\n"
    )
    assert a.http.put(f"/v1/sessions/{session}/modules", json={"modules_csv": hold}).status_code == 200
    answers: list[httpx.Response] = []
    holding = threading.Thread(target=lambda: answers.append(b.run(session, "Execute Module", "Hold")))
    holding.start()
    _wait_for_page_text(server_url, browser, "/held/")
    b.process.send_signal(signal.SIGSTOP)

    # A only reads, so the version B started from stays the store's: B must still drop the change the store refused.
    assert a.http.get(f"/v1/sessions/{session}/variables").status_code == 200
    b.process.send_signal(signal.SIGCONT)
    holding.join(timeout=WAIT_S)
    assert not holding.is_alive(), "B's step and its refused save must be over before the store is read"
    refused = answers[0]
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "E0109"), "a change the store refused is not done"
    assert "stale" not in b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]

    assert a.run(session, "Evaluate", "${written}", "1 + 1").status_code == 200
    for server in (a, b):
        variables = server.http.get(f"/v1/sessions/{session}/variables").json()["variables"]
        assert (variables.get("written"), variables.get("stale")) == (["2"], None)
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_a_webdriver_server_that_cannot_be_reached_for_a_moment_loses_no_session(servers, server_url, site):
    relay = Relay(server_url)
    relay.up()
    a, b = servers(), servers()
    session = a.start(relay.url, f"{site}/fields.html")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200
    browser = a.run(session, "Get Driver Session Id").json()["data"]["result"]
    a.stop()

    relay.down()
    unreachable = b.run(session, "Evaluate", "${n}", "2 + 2")
    assert (unreachable.status_code, unreachable.json()["detail"]["code"]) == (500, "E0101")
    assert unreachable.json()["detail"]["message"].endswith("send the request again."), "a remote caller reads no connection error"
    relay.up()

    assert b.run(session, "Get Driver Session Id").json()["data"]["result"] == browser, "the session survives the outage"
    assert b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["n"] == ["2"]
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200
    relay.down()


def test_a_browser_another_server_closed_is_not_handed_out_again(servers, server_url, site):
    a, b = servers(), servers()
    session = a.start(server_url, f"{site}/fields.html")
    browser = a.run(session, "Get Driver Session Id").json()["data"]["result"]

    assert b.run(session, "Close And Terminate App").status_code == 200
    assert not _browser_session_alive(server_url, browser)

    assert a.run(session, "Get Driver Session Id").json()["data"]["result"] is None
    assert a.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_a_change_is_saved_while_another_request_still_holds_the_session(servers, server_url, site):
    a, b = servers(), servers()
    session = a.start(server_url, f"{site}/fields.html")
    _send_while_it_runs(a, session, "Sleep", "30")

    later = "module_name,module_step,param_1,param_2\nLater,Evaluate,${later},1\n"
    assert a.http.put(f"/v1/sessions/{session}/modules", json={"modules_csv": later}).status_code == 200
    a.kill()

    assert b.run(session, "Execute Module", "Later").status_code == 200, "a change A reported must outlive A"
    assert b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["later"] == ["1"]
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_a_moved_session_stays_its_callers(servers, server_url, site):
    callers = {"OPTICS_API_TOKENS": "ada:token-of-ada,bob:token-of-bob"}
    a, b = servers(**callers), servers(**callers)
    for server in (a, b):
        server.http.headers["Authorization"] = "Bearer token-of-ada"
    session = a.start(server_url, f"{site}/fields.html")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200
    bob = httpx.Client(base_url=b.http.base_url, timeout=60, headers={"Authorization": "Bearer token-of-bob"})

    step = {"mode": "keyword", "keyword": "Evaluate", "params": ["${n}", "0"]}
    assert bob.post(f"/v1/sessions/{session}/action", json=step).status_code == 404
    assert bob.delete(f"/v1/sessions/{session}/stop").status_code == 404
    assert b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["n"] == ["2"], "its caller reaches it on any server"
    assert bob.get(f"/v1/sessions/{session}/variables").status_code == 404, "another caller never does"
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


@pytest.mark.parametrize(("tokens", "token"), [
    pytest.param({"OPTICS_API_TOKEN": "token-of-a"}, "token-of-a", id="shared-token"),
    pytest.param({"OPTICS_API_TOKENS": "ada:token-of-ada"}, "token-of-ada", id="named-callers"),
])
def test_a_server_without_tokens_does_not_take_up_a_session_a_token_started(servers, server_url, site, tokens, token):
    a, b = servers(**tokens), servers()
    a.http.headers["Authorization"] = f"Bearer {token}"
    session = a.start(server_url, f"{site}/fields.html")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200

    assert b.run(session, "Evaluate", "${n}", "0").status_code == 404, "a caller without a token never takes it up"
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 404
    assert a.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["n"] == ["2"]
    assert a.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_a_server_that_would_refuse_the_start_does_not_take_the_session_up(servers, server_url, site):
    a, b = servers(), servers(OPTICS_DRIVER_ALLOWED_HOSTS="")
    session = a.start(server_url, f"{site}/fields.html")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200

    taken_up = b.run(session, "Evaluate", "${n}", "2 + 2")
    started = b.http.post("/v1/sessions/start", json={"driver_sources": [{"selenium": {"url": server_url, "capabilities": {
        "browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}}}]})
    assert (taken_up.status_code, taken_up.json()["detail"]["code"]) == (400, "E0501")
    assert (started.status_code, started.json()["detail"]["code"]) == (400, "E0501")
    assert a.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["n"] == ["2"], "the session stays where it runs"
    assert a.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_every_worker_serves_every_session(servers, server_url, site):
    server = servers("--workers", "3")
    # A kept-alive connection stays with one worker; a client behind a proxy reaches any of them.
    server.http.headers["Connection"] = "close"
    session = server.start(server_url, f"{site}/fields.html")

    answers = [server.run(session, "Evaluate", f"${{n{i}}}", f"{i} * 2").status_code for i in range(20)]

    assert answers == [200] * 20
    variables = server.http.get(f"/v1/sessions/{session}/variables").json()["variables"]
    assert [variables[f"n{i}"] for i in range(20)] == [[str(i * 2)] for i in range(20)]
    assert server.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


@pytest.mark.skipif(os.name == "nt", reason="the store's mode is a POSIX file mode")
def test_a_store_that_others_can_read_is_made_private(servers, tmp_path):
    """The store holds each session's driver settings, which can carry a grid's credentials."""
    store = tmp_path / "sessions.db"
    store.touch()
    store.chmod(0o644)
    servers()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600


def test_workers_without_a_store_are_refused(tmp_path):
    refused = subprocess.run([OPTICS, "serve", "--workers", "2"], capture_output=True, text=True, timeout=60,
                             env={k: v for k, v in os.environ.items() if k != "OPTICS_SESSION_STORE"})
    assert refused.returncode != 0
    assert "--session-store" in refused.stderr


def _require_playwright_chromium() -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    try:
        with playwright.sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


def test_a_session_whose_browser_lives_in_its_server_stays_with_that_server(servers):
    _require_playwright_chromium()
    a, b = servers(), servers()
    started = a.http.post("/v1/sessions/start", json={
        "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
        "elements_sources": ["playwright_find_element"],
    })
    session = started.json()["session_id"]

    moved = b.run(session, "Evaluate", "${n}", "1 + 1")
    assert (moved.status_code, moved.json()["detail"]["code"]) == (409, "E0110")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200

    a.stop()
    assert b.http.get(f"/v1/sessions/{session}/variables").status_code == 404, "its server ends it on the way out"
