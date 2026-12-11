"""Journeys of `optics serve` processes that share their sessions through one store, driving a real Chrome."""

import base64
import functools
import os
import re
import shutil
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2 as httpx
import pytest

from tests.integration.test_selenium_journey import FIXTURE

pytestmark = pytest.mark.black_box

OPTICS = shutil.which("optics", path=str(Path(sys.executable).parent))
LEASE_S = 2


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

    def __init__(self, store: Path, *extra: str, credentials: dict[str, str]):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        env = {**os.environ, "OPTICS_SESSION_LEASE_S": str(LEASE_S),
               "OPTICS_DRIVER_ALLOWED_HOSTS": "127.0.0.1", "OPTICS_BROWSER_ALLOWED_HOSTS": "127.0.0.1"}
        env.pop("OPTICS_API_TOKEN", None)
        env.pop("OPTICS_API_TOKENS", None)
        env.pop("OPTICS_MAX_SESSIONS_PER_CALLER", None)
        env.pop("OPTICS_SESSION_TRANSFER_KEY", None)
        env.update(credentials)
        self.access_log = store.parent / f"serve-{self.port}-{secrets.token_hex(4)}.log"
        command = [OPTICS]
        if sys.platform == "win32":
            command = [sys.executable, str(Path(__file__).with_name("windows_serve.py"))]
            env["OPTICS_TEST_SERVE_LOG"] = str(self.access_log)
        with self.access_log.open("a") as log:
            self.process = subprocess.Popen(
                [*command, "serve", "--port", str(self.port), "--session-store", str(store), *extra],
                env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NEW_CONSOLE if sys.platform == "win32" else 0,
            )
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=60)
        if "OPTICS_API_TOKEN" in credentials:
            self.http.headers["Authorization"] = f"Bearer {credentials['OPTICS_API_TOKEN']}"
        try:
            self.wait_until_ready()
        except BaseException as startup_error:
            self.http.close()
            try:
                self.kill()
            except (OSError, subprocess.SubprocessError) as cleanup_error:
                startup_error.add_note(f"Server cleanup also failed: {cleanup_error}")
            raise

    def wait_until_ready(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            assert self.process.poll() is None, self.access_log.read_text(errors="replace")[-4000:]
            try:
                if self.http.get("/health", timeout=2).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        raise AssertionError(f"optics serve did not start\n{self.access_log.read_text(errors='replace')[-4000:]}")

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
        if sys.platform == "win32":
            self.access_log.with_suffix(".stop").touch()
        else:
            self.process.send_signal(signal.SIGTERM)
        # Playwright allows 15s for actions plus 30s for its driver to exit.
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired as error:
            error.add_note(self.access_log.read_text(errors="replace")[-4000:])
            raise

    def kill(self) -> None:
        if self.process.poll() is not None:
            return
        if sys.platform == "win32":
            # Terminate the interpreter too when the virtual environment uses an exe launcher.
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.process.pid)], check=True, timeout=30)
        else:
            self.process.kill()
        self.process.wait(timeout=30)

    def close(self) -> None:
        self.http.close()
        if self.process.poll() is None:
            try:
                self.stop()
            finally:
                self.kill()


@pytest.fixture
def servers(tmp_path):
    credentials = {"OPTICS_API_TOKEN": secrets.token_hex(), "OPTICS_SESSION_TRANSFER_KEY": secrets.token_hex()}
    with ExitStack() as cleanup:
        def serve(*extra: str, store: str = "sessions.db", transfers: bool = False, callers: dict | None = None) -> Server:
            settings = credentials.copy() if transfers else {}
            if callers:
                settings.pop("OPTICS_API_TOKEN", None)
                settings["OPTICS_API_TOKENS"] = ",".join(f"{name}:{token}" for name, token in callers.items())
                settings["OPTICS_MAX_SESSIONS_PER_CALLER"] = "1"
            server = Server(tmp_path / store, *extra, credentials=settings)
            if callers:
                server.http.headers["Authorization"] = f"Bearer {callers['alice']}"
            cleanup.callback(server.close)
            return server

        yield serve


def _crash_during_streamed_step(server: Server, observer: Server, sid: str) -> None:
    with observer.http.stream("GET", f"/v1/sessions/{sid}/events") as events, ThreadPoolExecutor(1) as pool:
        events.raise_for_status()
        assert server.http.post(f"/v1/sessions/{sid}/migrate").status_code == 409
        action = pool.submit(server.run, sid, "Sleep", "60")
        try:
            for line in events.iter_lines():
                assert not action.done(), "the subscriber must see the start before the action returns"
                if "Starting keyword: Sleep" in line:
                    break
            else:
                pytest.fail("event stream closed before the command started")
        finally:
            server.kill()
        with pytest.raises(httpx.TransportError):
            action.result(timeout=10)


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

    restarted = servers()
    _crash_during_streamed_step(b, restarted, session)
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
        "Hold,Enter Text,css=input[aria-label^='Last'],stale\n"
    )
    assert a.http.put(f"/v1/sessions/{session}/modules", json={"modules_csv": hold}).status_code == 200
    with ThreadPoolExecutor(1) as pool:
        holding = pool.submit(b.run, session, "Execute Module", "Hold")
        _wait_for_page_text(server_url, browser, "/held/")
        assert b.http.get(f"/v1/sessions/{session}/variables").json()["variables"]["stale"] == ["0"]
        b.process.send_signal(signal.SIGSTOP)
        try:
            assert a.run(session, "Evaluate", "${written}", "1 + 1").status_code == 200
        finally:
            b.process.send_signal(signal.SIGCONT)
        assert holding.result(timeout=60).status_code == 409

    assert a.run(session, "Get Text", "css=#typed").json()["data"]["result"] == "/held/"
    for server in (a, b):
        variables = server.http.get(f"/v1/sessions/{session}/variables").json()["variables"]
        assert (variables.get("written"), variables.get("stale")) == (["2"], None)
    assert b.http.delete(f"/v1/sessions/{session}/stop").status_code == 200


def test_every_worker_serves_every_session(servers, server_url, site):
    server = servers("--workers", "2")
    # A kept-alive connection stays with one worker; a client behind a proxy reaches any of them.
    server.http.headers["Connection"] = "close"
    session = server.start(server_url, f"{site}/fields.html")

    server.run(session, "Evaluate", "${answer}", "6 * 7").raise_for_status()
    # Uvicorn logs the handling PID and request path together at the HTTP boundary.
    path = f"/v1/sessions/{session}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        reply = server.http.get(f"{path}/variables").raise_for_status()
        assert reply.json()["variables"]["answer"] == ["42"]
        lines = server.access_log.read_text(errors="replace")
        writers = set(re.findall(rf'pid=(\d+).*"POST {path}/action HTTP', lines))
        readers = set(re.findall(rf'pid=(\d+).*"GET {path}/variables HTTP', lines))
        if writers and readers - writers:
            break
        time.sleep(0.05)
    else:
        pytest.fail("no second worker served the variable written by the first")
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
    assert (moved.status_code, moved.json()["detail"]["code"]) == (409, "E0110")
    assert a.run(session, "Evaluate", "${n}", "1 + 1").status_code == 200

    a.stop()
    assert b.http.get(f"/v1/sessions/{session}/variables").status_code == 404, "its server ends it on the way out"


def test_a_named_session_keeps_its_owner_and_limit_across_workers_and_stores(servers, server_url, site):
    callers = {name: secrets.token_hex() for name in ("alice", "bob")}
    bob = {"Authorization": f"Bearer {callers['bob']}"}
    a, b = (servers(transfers=True, callers=callers) for _ in range(2))
    # The destination identifies the same caller using its own bearer tokens.
    destination_callers = {name: secrets.token_hex() for name in callers}
    destination = servers(store="destination.db", transfers=True, callers=destination_callers)
    sid = a.start(server_url, f"{site}/fields.html")
    path = f"/v1/sessions/{sid}"
    a.stop()
    assert b.http.post("/v1/sessions/start", json={}).status_code == 429
    assert b.http.get(f"{path}/variables").status_code == 200
    for method, suffix in (("GET", "variables"), ("GET", "events"), ("GET", "workspace/stream"),
                           ("POST", "export"), ("POST", "migrate"), ("DELETE", "stop")):
        with b.http.stream(method, f"{path}/{suffix}", headers=bob) as denied:
            assert denied.status_code == 404
    exported = b.http.post(f"{path}/export").raise_for_status().json()
    assert exported["snapshot"]["recipe"]["rest_caller"] == "alice"
    assert callers["alice"] not in str(exported["snapshot"])
    move = {"destination": destination.http.get("/v1/sessions/store").json()["store_id"], "digest": exported["digest"]}
    release = b.http.post(f"{path}/migrate", json=move).raise_for_status().json()
    assert b.http.post(f"{path}/migrate", json=move, headers=bob).status_code == 404
    assert b.http.post(f"{path}/migrate", json=move).json() == release

    transfer = {"snapshot": exported["snapshot"], "release": release}
    other = {"Authorization": f"Bearer {destination_callers['bob']}"}
    entry = "/v1/sessions/import"
    assert destination.http.post(entry, json=transfer, headers=other).status_code == 404
    occupied = destination.start(server_url, f"{site}/fields.html")
    assert destination.http.post(entry, json=transfer).status_code == 429
    destination.http.delete(f"/v1/sessions/{occupied}/stop").raise_for_status()
    opened = destination.http.post(entry, json=transfer).raise_for_status().json()
    assert opened["session_id"] == sid
    assert destination.http.post(entry, json=transfer).json() == opened
    destination.stop()
    restarted = servers(store="destination.db", transfers=True, callers=destination_callers)
    assert restarted.http.delete(f"{path}/stop", headers=other).status_code == 404
    assert restarted.http.post("/v1/sessions/start", json={}).status_code == 429
    assert restarted.run(sid, "Get Driver Session Id").json()["data"]["result"] == opened["driver_id"]
    restarted.http.delete(f"{path}/stop").raise_for_status()


def test_an_idle_browser_moves_between_independent_stores_once(servers, server_url, site):
    source = servers(transfers=True)
    target = servers(store="destination.db", transfers=True)
    destination = target.http.get("/v1/sessions/store").json()["store_id"]
    sid = source.start(server_url, f"{site}/fields.html")
    path = f"/v1/sessions/{sid}"
    browser = source.run(sid, "Get Driver Session Id").raise_for_status().json()["data"]["result"]
    source.run(sid, "Enter Text", "css=input[aria-label^='First']", "Ada").raise_for_status()

    # The idle request and the stream must observe the same ownership across HTTP connections.
    with source.http.stream("GET", f"{path}/events") as stream:
        stream.raise_for_status()
        assert source.http.post(f"{path}/migrate").status_code == 409
        assert source.http.post(f"{path}/export").status_code == 409

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        idle = source.http.post(f"{path}/export")
        if idle.status_code != 409:
            idle.raise_for_status()
            break
        time.sleep(0.05)
    else:
        pytest.fail("the server did not release the disconnected stream")
    source.run(sid, "Evaluate", "${saved}", "40 + 2").raise_for_status()
    exported = source.http.post(f"{path}/export").raise_for_status().json()
    image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7V8AAAAASUVORK5CYII="
    source.http.post(f"{path}/templates", json={"name": "sample", "image_base64": image}).raise_for_status()
    move = {"destination": destination, "digest": exported["digest"]}
    assert source.http.post(f"{path}/migrate", json=move).status_code == 409

    exported = source.http.post(f"{path}/export").raise_for_status().json()
    move["digest"] = exported["digest"]
    release = source.http.post(f"{path}/migrate", json=move).raise_for_status().json()
    source.stop()
    source = servers(transfers=True)
    assert source.http.post(f"{path}/migrate", json=move).json() == release
    assert source.http.get(f"{path}/variables").status_code == 404

    transfer = {"snapshot": exported["snapshot"], "release": release}
    assert source.http.post("/v1/sessions/import", json=transfer).status_code == 403
    forged = {**transfer, "snapshot": {**transfer["snapshot"], "recipe": {}}}
    assert target.http.post("/v1/sessions/import", json=forged).status_code == 403
    assert target.http.get(f"{path}/variables").status_code == 404

    result = target.http.post("/v1/sessions/import", json=transfer).raise_for_status().json()
    assert (result["session_id"], result["driver_id"]) == (sid, browser)
    assert target.http.post("/v1/sessions/import", json=transfer).json() == result
    assert target.http.post(f"{path}/migrate").json()["status"] == "detached"
    target.kill()
    target = servers(store="destination.db", transfers=True)
    assert target.http.get(f"{path}/variables").json()["variables"]["saved"] == ["42"]
    assert target.run(sid, "Get Text", "css=#typed").json()["data"]["result"] == "/Ada/"
    restored = target.http.post(f"{path}/export").raise_for_status().json()["snapshot"]["state"]
    assert base64.b64decode(restored["templates"]["sample"]["data"]) == base64.b64decode(image)
    assert any("Evaluate" in event["message"] for event in restored["pending_events"])

    target.http.delete(f"{path}/stop").raise_for_status()
    assert target.http.post("/v1/sessions/import", json=transfer).status_code == 409
    assert not _browser_session_alive(server_url, browser)
