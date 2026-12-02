"""Journeys of `optics serve` processes that share their sessions through one store, driving a real Chrome."""

import contextlib
import functools
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests.integration.test_selenium_journey import FIXTURE, server_url  # noqa: F401  (the chromedriver fixture)

pytestmark = pytest.mark.black_box

OPTICS = shutil.which("optics", path=str(Path(sys.executable).parent))
LEASE_S = 2
# On Windows SIGTERM kills outright; uvicorn shuts down cleanly on Ctrl+Break, which reaches only a process group of its own.
GRACEFUL = signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
OWN_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0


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

    def __init__(self, store: Path, *extra: str):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        env = {**os.environ, "OPTICS_SESSION_LEASE_S": str(LEASE_S)}
        env.pop("OPTICS_API_TOKEN", None)
        self.process = subprocess.Popen(
            [OPTICS, "serve", "--port", str(self.port), "--session-store", str(store), *extra],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=OWN_GROUP,
        )
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=60)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "optics serve exited while starting"
            try:
                if self.http.get("/health").status_code == 200:
                    return
            except httpx.TransportError:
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
        self.process.kill()
        self.process.wait(timeout=30)


@pytest.fixture
def servers(tmp_path):
    started: list[Server] = []

    def serve(*extra: str) -> Server:
        server = Server(tmp_path / "sessions.db", *extra)
        started.append(server)
        return server

    yield serve
    for server in started:
        if server.process.poll() is None:
            server.kill()


def _send_and_crash_while_it_runs(server: Server, session_id: str, *step: str) -> None:
    """Send a step, wait until the session's events say it runs, then kill the server mid-step."""
    def send() -> None:
        with contextlib.suppress(httpx.TransportError):
            server.run(session_id, *step)

    threading.Thread(target=send, daemon=True).start()
    _wait_until_it_runs(server, session_id, step[0])
    server.kill()


def _wait_until_it_runs(server: Server, session_id: str, keyword: str) -> None:
    with server.http.stream("GET", f"/v1/sessions/{session_id}/events") as events:
        next(line for line in events.iter_lines() if f"Starting keyword: {keyword}" in line)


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


def test_a_session_moves_between_servers_and_survives_a_restart_and_a_crash(servers, server_url, site):  # noqa: F811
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
def test_a_server_that_wakes_up_after_losing_its_lease_changes_nothing(servers, server_url, site):  # noqa: F811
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
    holding = threading.Thread(target=b.run, args=(session, "Execute Module", "Hold"))
    holding.start()
    _wait_for_page_text(server_url, browser, "/held/")
    b.process.send_signal(signal.SIGSTOP)

    assert a.run(session, "Evaluate", "${written}", "1 + 1").status_code == 200
    b.process.send_signal(signal.SIGCONT)
    holding.join(timeout=60)

    for server in (a, b):
        variables = server.http.get(f"/v1/sessions/{session}/variables").json()["variables"]
        assert (variables.get("written"), variables.get("stale")) == (["2"], None)
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_every_worker_serves_every_session(servers, server_url, site):  # noqa: F811
    server = servers("--workers", "3")
    # A kept-alive connection stays with one worker; a client behind a proxy reaches any of them.
    server.http.headers["Connection"] = "close"
    session = server.start(server_url, f"{site}/fields.html")

    answers = [server.run(session, "Evaluate", f"${{n{i}}}", f"{i} * 2").status_code for i in range(20)]

    assert answers == [200] * 20
    variables = server.http.get(f"/v1/sessions/{session}/variables").json()["variables"]
    assert [variables[f"n{i}"] for i in range(20)] == [[str(i * 2)] for i in range(20)]
    assert server.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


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
    assert (moved.status_code, moved.json()["detail"]["code"]) == (409, "E0108")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200

    a.stop()
    assert b.http.get(f"/v1/sessions/{session}/variables").status_code == 404, "its server ends it on the way out"
