"""The chrome driver against a real Chromium with the bundled extension, the shipped launcher, native host and broker."""
from __future__ import annotations

import contextlib
import csv
import getpass
import http.server
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET  # nosec B405
from urllib.parse import quote
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from optics_framework.common import utils
from optics_framework.common.driver_interface import ScreenChange
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import PopupDetect
from optics_framework.common.utils import SpecialKey
from optics_framework.engines.drivers.chrome import Chrome
from optics_framework.engines.drivers.chrome_bridge import browsers, install, protocol
from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient, BridgeError
from optics_framework.engines.elementsources.chrome_screen import ChromeScreen
from optics_framework.helper.execute import run_project
from tests.conftest import set_home, wait_until
from tests.integration import network_checks
from tests.integration.network_shop import COOKIE, TICKET
from tests.units.engines.drivers.chrome_bridge.conftest import bridge_pids

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="native host is registered through HKCU on Windows")

SITE = pathlib.Path(__file__).parent / "chrome_bridge_site"
SLOW_TARGET_SECONDS = 18
# The account's own home, not $HOME, which isolated runs point at a temp folder.
REAL_EASYOCR_MODELS = pathlib.Path(os.environ.get("EASYOCR_MODULE_PATH") or os.path.expanduser(f"~{getpass.getuser()}/.EasyOCR"))
CAPS = {"auto_launch": False}
COUNT_CONNECT_CALLS = (
    "self.__opticsConnectCalls = [];"
    "const original = chrome.runtime.connectNative.bind(chrome.runtime);"
    "chrome.runtime.connectNative = (name) => { self.__opticsConnectCalls.push(Date.now()); return original(name); };"
)


def pass_time(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(0.5)


def pid_alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()
    return bool(out) and not out.startswith("Z")


@pytest.fixture(scope="session")
def chromium_binary() -> str:
    """A Chromium that accepts --load-extension: OPTICS_CHROME_E2E_BIN, else the one Playwright installed."""
    override = os.environ.get("OPTICS_CHROME_E2E_BIN")
    found = override or _playwright_chromium()
    if found and os.path.isfile(found) and os.access(found, os.X_OK):
        return found
    if os.environ.get("CI"):
        pytest.fail(f"no Chromium for the chrome bridge e2e (OPTICS_CHROME_E2E_BIN={override!r}, Playwright: {found!r})")
    pytest.skip("no Chromium that accepts --load-extension: set OPTICS_CHROME_E2E_BIN or run `playwright install chromium`")


def _playwright_chromium() -> str | None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        return playwright.chromium.executable_path


class _SiteHandler(http.server.SimpleHTTPRequestHandler):
    hits: Counter[str] = Counter()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(SITE), **kwargs)

    def do_GET(self) -> None:
        if self.path.startswith("/frame-xorigin.html"):
            inner = parse_qs(urlsplit(self.path).query).get("inner", ["frame-inner.html"])[0]
            self._send_html((SITE / "frame.html").read_text(encoding="utf-8").replace('src="frame-inner.html"', f'src="{inner}"'))
        elif self.path.startswith(("/hit/", "/slow-target")):
            _SiteHandler.hits[self.path] += 1
            if self.path.startswith("/slow-target"):
                threading.Event().wait(SLOW_TARGET_SECONDS)
            self._send_html("<!doctype html><title>Arrived</title><p>Arrived</p>")
        elif self.path.startswith("/no-content"):
            self.send_response(204)
            self.end_headers()
        elif self.path.startswith("/go?"):
            self.send_response(302)
            self.send_header("Location", parse_qs(urlsplit(self.path).query)["to"][0])
            self.end_headers()
        else:
            super().do_GET()

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        return None


def _served_as(host: str) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://{host}:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="session")
def site() -> Iterator[str]:
    yield from _served_as("127.0.0.1")


@pytest.fixture(scope="session")
def other_site() -> Iterator[str]:
    """Another site, not only another port, so Chrome gives its frames their own process."""
    yield from _served_as("localhost")


class CdpError(Exception):
    pass


class Devtools:
    """A CDP connection to the browser, used only to observe pages and the extension's service worker."""

    def __init__(self, user_data: pathlib.Path) -> None:
        from websockets.sync.client import connect

        port_file = user_data / "DevToolsActivePort"
        lines = wait_until(lambda: port_file.is_file() and port_file.read_text().split(), timeout=20.0, what="DevToolsActivePort")
        self.ws = connect(f"ws://127.0.0.1:{lines[0]}{lines[1]}", max_size=None, open_timeout=10)
        self._next = 0
        self._lock = threading.Lock()

    def call(self, method: str, params: dict[str, Any] | None = None, session: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._next += 1
            request: dict[str, Any] = {"id": self._next, "method": method, "params": params or {}}
            if session:
                request["sessionId"] = session
            self.ws.send(json.dumps(request))
            while True:
                reply = json.loads(self.ws.recv(timeout=15))
                if reply.get("id") == self._next:
                    if "error" in reply:
                        raise CdpError(reply["error"])
                    return reply["result"]

    def target(self, url_part: str, kind: str = "page") -> dict[str, Any] | None:
        return next((t for t in self.call("Target.getTargets")["targetInfos"] if t["type"] == kind and url_part in t["url"]), None)

    def pages(self) -> list[dict[str, Any]]:
        return [t for t in self.call("Target.getTargets")["targetInfos"] if t["type"] == "page"]

    @contextlib.contextmanager
    def session(self, url_part: str, kind: str = "page") -> Iterator[str]:
        target = wait_until(lambda: self.target(url_part, kind), what=f"a {kind} at {url_part}")
        session = self.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})["sessionId"]
        try:
            yield session
        finally:
            self.call("Target.detachFromTarget", {"sessionId": session})

    def evaluate(self, url_part: str, expression: str, kind: str = "page") -> Any:
        with self.session(url_part, kind) as session:
            result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, session)
        return result["result"].get("value")

    def activate(self, url_part: str) -> None:
        target = wait_until(lambda: self.target(url_part), what=f"a page at {url_part}")
        self.call("Target.activateTarget", {"targetId": target["targetId"]})

    def dismiss_dialog(self, url_part: str) -> None:
        if self.target(url_part) is None:
            return
        with self.session(url_part) as session, contextlib.suppress(CdpError):
            self.call("Page.handleJavaScriptDialog", {"accept": True}, session)

    def close(self) -> None:
        self.ws.close()


@dataclass
class Bridge:
    site: str
    chrome: subprocess.Popen
    devtools: Devtools
    client: BridgeClient
    broker_pid: int | None = None
    host_pids: list[int] = field(default_factory=list)

    def url(self, page: str) -> tuple[str, str]:
        token = uuid.uuid4().hex[:10]
        return f"{self.site}/{page}?t={token}", token

    def value(self, token: str, expression: str) -> Any:
        return self.devtools.evaluate(token, expression)


def _launch_chromium(binary: str, user_data: pathlib.Path, crash: pathlib.Path, extension: pathlib.Path, url: str) -> subprocess.Popen:
    args = [
        binary,
        "--headless=new",
        # Containers and CI runners give Chromium no usable sandbox on Linux.
        *(["--no-sandbox"] if sys.platform.startswith("linux") else []),
        "--use-mock-keychain",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-debugging-port=0",
        f"--crash-dumps-dir={crash}",
        f"--user-data-dir={user_data}",
        f"--disable-extensions-except={extension}",
        f"--load-extension={extension}",
        url,
    ]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _stop_chromium(chrome: subprocess.Popen) -> None:
    if chrome.poll() is None:
        chrome.terminate()
    try:
        chrome.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        chrome.kill()
        chrome.wait(timeout=10.0)


def _survivors(pids: list[int], seconds: float) -> list[int]:
    deadline = time.monotonic() + seconds
    alive = [pid for pid in pids if pid_alive(pid)]
    while alive and time.monotonic() < deadline:
        time.sleep(0.1)
        alive = [pid for pid in alive if pid_alive(pid)]
    return alive


def _stop_bridge_processes(bridge: Bridge) -> list[str]:
    """Quit the browser, then check that its native hosts exit and the broker stops on SIGTERM within 5 s each."""
    _stop_chromium(bridge.chrome)
    hosts = _survivors(bridge.host_pids, 5.0)
    brokers = _survivors([bridge.broker_pid] if bridge.broker_pid else [], 0)
    for pid in brokers:
        os.kill(pid, signal.SIGTERM)
    stubborn = _survivors(brokers, 5.0)
    for pid in _survivors(hosts + stubborn, 0):
        os.kill(pid, signal.SIGKILL)
    return [f"native host {pid} outlived the browser" for pid in hosts] + [f"broker {pid} ignored SIGTERM" for pid in stubborn]


@contextlib.contextmanager
def running_bridge(binary: str, site_url: str, *, with_host: bool = True) -> Iterator[Bridge]:
    """A headless Chromium wired to Optics the way a user's is: ``ensure_bootstrapped`` writes the launcher and manifest."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="ocbe", dir=tempfile.gettempdir()))
    user_data = work / "udd"
    with pytest.MonkeyPatch.context() as env:
        set_home(env, work / "home")
        env.setenv("OPTICS_HOME", str(work / "home" / ".optics"))
        env.setenv("OPTICS_CHROME_BRIDGE_HOME", str(work / "state"))
        env.setenv("OPTICS_CHROME_BRIDGE_SOCKET", str(work / "b.sock"))
        env.setenv("OPTICS_CHROME_BRIDGE_HOST_DIR", str(user_data / "NativeMessagingHosts"))
        env.setenv("OPTICS_NON_INTERACTIVE", "1")
        for name in ("OPTICS_CHROME_BRIDGE_ENDPOINT", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "CHROME_CONFIG_HOME"):
            env.delenv(name, raising=False)
        install.ensure_bootstrapped()
        if not with_host:
            shutil.rmtree(user_data / "NativeMessagingHosts")
        chrome = _launch_chromium(binary, user_data, work / "crash", protocol.installed_extension_dir(), f"{site_url}/user.html")
        try:
            devtools = Devtools(user_data)
        except BaseException:
            _stop_chromium(chrome)
            shutil.rmtree(work, ignore_errors=True)
            raise
        bridge = Bridge(site_url, chrome, devtools, BridgeClient(auto_start=False))
        try:
            if with_host:
                health = wait_until(_connected_health(bridge.client), timeout=30.0, what="the extension to connect through the shipped launcher")
                bridge.broker_pid = health["pid"]
                # The broker does not know the ids of the native hosts, so they come from the process table.
                bridge.host_pids = wait_until(lambda: sorted(bridge_pids(chrome.pid) - {bridge.broker_pid}), what="the browser's native host")
            yield bridge
        finally:
            bridge.devtools.close()
            leaks = _stop_bridge_processes(bridge)
            shutil.rmtree(work, ignore_errors=True)
    if leaks:
        pytest.fail("; ".join(leaks))


def _connected_health(client: BridgeClient) -> Callable[[], dict[str, Any] | None]:
    def check() -> dict[str, Any] | None:
        try:
            health = client.health(timeout_s=2.0)
        except BridgeError:
            return None
        return health if health.get("connections") else None

    return check


@pytest.fixture(scope="module")
def bridge(chromium_binary: str, site: str) -> Iterator[Bridge]:
    with running_bridge(chromium_binary, site) as running:
        yield running


@pytest.fixture
def fresh_bridge(chromium_binary: str, site: str) -> Iterator[Bridge]:
    with running_bridge(chromium_binary, site) as running:
        yield running


@pytest.fixture
def user_tab(bridge: Bridge) -> Iterator[str]:
    """A loaded, active tab the user opened, not Optics; yields its token."""
    url, token = bridge.url("user.html")
    target = bridge.devtools.call("Target.createTarget", {"url": url})["targetId"]
    wait_until(lambda: bridge.value(token, "document.readyState") == "complete", what="the user's tab to load")
    bridge.devtools.activate(token)
    yield token
    if bridge.devtools.target(token) is not None:
        bridge.devtools.call("Target.closeTarget", {"targetId": target})


@pytest.fixture
def chrome(bridge: Bridge) -> Iterator[Callable[..., tuple[Chrome, str]]]:
    """Open a fixture page in a tab Optics owns; returns the driver and the page's token for ``bridge.value``."""
    made: list[Chrome] = []

    def open_page(page: str, **caps: Any) -> tuple[Chrome, str]:
        url, token = bridge.url(page)
        driver = Chrome({"capabilities": {**CAPS, **caps}})
        made.append(driver)
        driver.launch_app(url)
        return driver, token

    yield open_page
    for driver in made:
        driver.terminate()


def test_driver_and_screen_journey(bridge, chrome):
    pages_before = len(bridge.devtools.pages())
    driver, token = chrome("form.html")
    screen = ChromeScreen(driver)
    html, _ = screen.get_page_source()
    assert "Optics Real Chrome" in html
    assert "super-secret-value" not in html
    rows = {row["loc"]: row for row in screen.get_interactive_elements(compact=True)}
    assert [rows[loc]["act"] for loc in ("css=#go", "css=#search", "css=#updates")] == [["tap"], ["tap", "input"], ["tap", "toggle"]]
    assert rows["css=#updates"]["checked"] is False
    assert driver.get_text_element(screen.locate("role=heading")) == "Optics Real Chrome"
    assert driver.get_text_element("#Trending") == "#Trending"
    driver.press_element(screen.locate("role=checkbox"))
    assert screen.locate("role=checkbox").checked is True
    assert screen.capture_screenshot_bytes().startswith(b"\x89PNG")
    search = screen.locate("placeholder=Type query")
    driver.enter_text_element(search, "bridge-ok")
    assert driver.select_option(screen.locate("css=#plan"), "Team yearly") is True
    assert bridge.value(token, "document.getElementById('plan').selectedOptions[0].text") == "Team yearly"
    assert driver.select_option(screen.locate("css=#plan"), "Pro") is True
    driver.press_element("text=Submit")
    assert driver.get_text_element("css=#out") == "ran:bridge-ok:pro"
    wait_until(lambda: any("e2e-console-warn" in r["message"] for r in driver.read_logs()), what="the console warning")
    driver.handle_dialogs(True)
    driver.press_element("text=Confirm Action")
    assert driver.get_text_element("css=#out") == "confirm:true"
    assert driver.dialog_message() == "Proceed?"
    driver.press_element("css=#open-modal")
    assert driver.popup_screen(None).matches(PopupDetect(text_contains=["Special Offer"])) == ["text_contains"]
    driver.press_element("text=No thanks")
    assert driver.popup_screen(None).matches(PopupDetect(text_contains=["Special Offer"])) is None
    driver.press_element("css=#next-link")
    screen.assert_elements(["Welcome to Page Two"], timeout=5)
    driver.go_back()
    screen.assert_elements(["Optics Real Chrome"], timeout=5)
    driver.launch_other_app(bridge.url("page2.html")[0])
    driver.switch_window("Optics Chrome E2E")
    assert driver.get_text_element("css=h1") == "Optics Real Chrome"
    driver.terminate()
    assert len(bridge.devtools.pages()) == pages_before


def test_go_back_returns_from_another_site(chrome, other_site):
    driver, _ = chrome("form.html")
    screen = ChromeScreen(driver)
    driver.execute_script(f"location.href = {json.dumps(other_site + '/page2.html')}")
    screen.assert_elements(["Welcome to Page Two"], timeout=5)
    driver.go_back()
    screen.assert_elements(["Optics Real Chrome"], timeout=5)
    driver.go_back()
    screen.assert_elements(["Optics Real Chrome"], timeout=5)


def test_large_page_source_and_screenshot(fresh_bridge):
    url, _ = fresh_bridge.url("big.html")
    driver = Chrome({"capabilities": CAPS})
    screen = ChromeScreen(driver)
    driver.launch_app(url)
    try:
        html, _ = screen.get_page_source()
        assert len(html) >= 300_000
        assert screen.count("css=.row button") == 4000
        assert driver.get_text_element(screen.locate("css=.row button", index=60)) == "Act 60"
        assert screen.capture_screenshot_bytes().startswith(b"\x89PNG")
        assert fresh_bridge.client.connections(), "the extension dropped off the broker"
    finally:
        driver.terminate()


def test_screen_reads_after_terminate_do_not_touch_the_user_tab(bridge, chrome, user_tab):
    driver, _ = chrome("form.html")
    driver.terminate()
    bridge.devtools.activate(user_tab)
    screen = ChromeScreen(driver)
    with pytest.raises(OpticsError) as closed:
        screen.get_page_source()
    assert closed.value.code == Code.E0106
    other = Chrome({"capabilities": {**CAPS, "tab": "active"}})
    other.launch_app()
    other.terminate()


async def test_mcp_session_leaves_the_user_tab_alone(bridge, chromium_binary, user_tab, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper import mcp_server

    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    pages_before = bridge.devtools.pages()
    url, _ = bridge.url("form.html")
    async with fastmcp.Client(mcp_server.build_server("core")) as mcp:
        started = await mcp.call_tool("start_session", {"driver": "chrome", "app": url, "capabilities": CAPS})
        screen = started.content[0].text
        assert 'button "Submit" [tap]' in screen
        box = re.search(r'(e\d+) input "Email me updates" \[tap,toggle\] \(unchecked\)', screen)
        ticked = await mcp.call_tool("tap", {"target": box[1]})
        assert "(checked)" in ticked.content[0].text
        await mcp.call_tool("terminate_session", {})
        assert [p["url"] for p in bridge.devtools.pages()] == [p["url"] for p in pages_before]
        profiles = json.loads((await mcp.read_resource("optics://browser-profiles"))[0].text)
    assert profiles["connected_count"] == 1
    connected = [row["browser"] for row in profiles["browsers"] if row["status"] == "connected"]
    assert connected == [browsers.detect_parent_browser(chromium_binary)[0]]


def test_attach_and_teardown_keep_the_user_tab(bridge, user_tab):
    before = bridge.devtools.target(user_tab)
    driver = Chrome({"capabilities": CAPS})
    driver.launch_app()
    assert driver.get_text_element("css=#mail") == "3 unread messages"
    driver.terminate()
    assert bridge.devtools.target(user_tab) == before
    with bridge.devtools.session(user_tab) as session:
        bridge.devtools.call("Runtime.evaluate", {"expression": "window.open('popup-child.html?u=theirs', 'theirs'); 1", "userGesture": True}, session)
    theirs = wait_until(lambda: bridge.devtools.target("u=theirs"), what="the popup the user opened")
    bridge.devtools.activate(user_tab)
    later = Chrome({"capabilities": CAPS})
    try:
        later.launch_app()
        assert later.get_text_element("css=#mail") == "3 unread messages"
        assert later.window_titles() == ["User Inbox"]
    finally:
        later.terminate()
    assert bridge.devtools.target("u=theirs") is not None
    bridge.devtools.call("Target.closeTarget", {"targetId": theirs["targetId"]})


def test_launch_after_a_followed_popup_closed_opens_a_tab_of_its_own(bridge, user_tab):
    url, token = bridge.url("page2.html")
    driver = Chrome({"capabilities": CAPS})
    driver.launch_app()
    try:
        with bridge.devtools.session(user_tab) as session:
            bridge.devtools.call("Runtime.evaluate", {"expression": "window.open('popup-child.html?u=followed', 'followed'); 1", "userGesture": True}, session)
        popup = wait_until(lambda: bridge.devtools.target("u=followed"), what="the popup")
        assert ChromeScreen(driver).locate("css=#done") is not None
        bridge.devtools.call("Target.closeTarget", {"targetId": popup["targetId"]})
        wait_until(lambda: bridge.devtools.target("u=followed") is None, what="the popup to close")
        driver.launch_app(url)
        assert bridge.devtools.target(token) is not None
        assert bridge.value(user_tab, "location.pathname") == "/user.html"
    finally:
        driver.terminate()


def test_another_run_takes_neither_a_held_tab_nor_what_its_run_was_told(bridge, chrome):
    driver, token = chrome("popup.html", trusted_input=True)
    with bridge.devtools.session(token) as session:
        bridge.devtools.call("Runtime.evaluate", {"expression": "window.open('popup-child.html', 'child'); 1", "userGesture": True}, session)
    wait_until(lambda: bridge.devtools.target("popup-child.html"), what="the popup")
    bridge.devtools.activate(token)
    other = Chrome({"capabilities": CAPS})
    try:
        with pytest.raises(OpticsError) as held:
            other.launch_app()
        assert held.value.code == Code.E0401
    finally:
        other.terminate()
    assert ChromeScreen(driver).locate("css=#done") is not None


@pytest.mark.parametrize("own_tab", [False, True], ids=["a new tab", "the run's own tab"])
def test_launch_fails_when_the_page_does_not_load_in_time(bridge, chrome, own_tab):
    slow = f"{bridge.site}/slow-target?t={uuid.uuid4().hex[:10]}"
    if own_tab:
        driver, _ = chrome("form.html", navigation_timeout_ms=2000)
    else:
        driver = Chrome({"capabilities": {**CAPS, "navigation_timeout_ms": 2000}})
    try:
        with pytest.raises(OpticsError, match="navigation_timeout_ms") as late:
            driver.launch_app(slow)
        assert late.value.code == Code.E0401
        if own_tab:
            assert driver.window_titles() == ["Optics Chrome E2E"]
    finally:
        driver.terminate()
    assert bridge.devtools.target(slow) is None


@pytest.mark.parametrize("own_tab", [False, True], ids=["a new tab", "the run's own tab"])
def test_launch_keeps_a_page_that_is_shown_and_still_loads(bridge, chrome, own_tab):
    if own_tab:
        driver, _ = chrome("form.html", navigation_timeout_ms=5000)
    else:
        driver = Chrome({"capabilities": {**CAPS, "navigation_timeout_ms": 5000}})
    try:
        driver.launch_app(f"{bridge.site}/loading.html?t={uuid.uuid4().hex[:10]}")
        assert ChromeScreen(driver).locate("css=#shown") is not None
        assert driver.window_titles() == ["Still Loading"]
    finally:
        driver.terminate()


def test_window_keywords_see_only_optics_tabs(bridge, chrome, user_tab):
    driver, _ = chrome("form.html")
    titles = driver.window_titles()
    assert "Optics Chrome E2E" in titles
    assert "User Inbox" not in titles
    with pytest.raises(OpticsError, match="User Inbox") as refused:
        driver.close_window("User Inbox")
    assert refused.value.code == Code.E0201
    assert bridge.devtools.target(user_tab) is not None


def test_popup_press_runs_the_page_handler_once_and_returns_to_the_opener(bridge, chrome):
    synthetic, token = chrome("popup.html")
    with pytest.raises(OpticsError) as blocked:
        synthetic.press_element("css=#open")
    assert blocked.value.code == Code.E0405
    assert "trusted_input" in (blocked.value.hint or "")
    assert bridge.value(token, "window.opens") == 1
    driver, token = chrome("popup.html", trusted_input=True)
    screen = ChromeScreen(driver)
    opener_body = screen.locate("css=body")
    driver.press_element("css=#open")
    assert screen.locate("css=#done") is not None
    with pytest.raises(OpticsError) as left_behind:
        driver.get_text_element(opener_body)
    assert left_behind.value.code == Code.E0201
    driver.press_element("css=#done")
    assert driver.get_text_element("css=#status") == "opener alive"
    assert bridge.value(token, "window.opens") == 1
    driver.press_element("css=#flash")
    assert driver.get_text_element("css=#status") == "opener alive"


@pytest.mark.parametrize(("locator", "field", "names", "other_site_frame"), [
    ("css=#resume", "resume", ["a.txt"], False),
    ("text=Resume", "resume", ["a.txt"], False),
    ("css=#attach", "hidden", ["a.txt", "b.txt"], False),
    ("css=#styled", "overlay", ["a.txt"], False),
    ("css=#shadowed", "shadowed", ["a.txt"], False),
    ("css=#framed", "framed", ["a.txt"], False),
    ("css=#framed", "framed", ["a.txt"], True),
], ids=["field", "label", "button of a hidden field", "button under a transparent field", "shadow root", "iframe", "iframe of another site"])
def test_upload_file_gives_the_files_to_the_field_the_press_opens(bridge, chrome, other_site, tmp_path, locator, field, names, other_site_frame):
    driver, token = chrome("upload.html")
    if other_site_frame:
        inner = f"{other_site}/upload-inner.html"
        bridge.value(token, f"document.getElementById('inner').src = '{inner}'")
        wait_until(lambda: bridge.devtools.target(inner, kind="iframe"), what="the frame of the other site")
    paths = [tmp_path / name for name in names]
    for path in paths:
        path.write_text("optics", encoding="utf-8")
    driver.upload_files(ChromeScreen(driver).locate(locator), [str(path) for path in paths])
    chosen = wait_until(lambda: bridge.value(token, "window.chosen").get(field), what=f"the files in the {field} field")
    assert chosen == names


def test_upload_file_refuses_an_element_that_opens_no_file_chooser(bridge, chrome, tmp_path):
    driver, token = chrome("upload.html", element_timeout_ms=500)
    note = str(tmp_path / "a.txt")
    pathlib.Path(note).write_text("optics", encoding="utf-8")
    screen = ChromeScreen(driver)
    plain, resume = screen.locate("css=#plain"), screen.locate("css=#resume")
    with pytest.raises(OpticsError, match="file field") as refused:
        driver.upload_files(plain, [note])
    assert refused.value.code == Code.E0405
    with pytest.raises(OpticsError, match="one file") as too_many:
        driver.upload_files(resume, [note, note])
    assert too_many.value.code == Code.E0405
    assert bridge.value(token, "window.chosen") == {}
    leave = screen.locate("css=#leave")
    with pytest.raises(OpticsError) as left_the_page:
        driver.upload_files(leave, [note])
    assert left_the_page.value.code == Code.E0405


@pytest.mark.parametrize(("selector", "code"), [("css=#disabled", Code.E0401), ("css=#covered", Code.E0201)])
def test_press_refuses_an_element_a_user_could_not_click(bridge, chrome, selector, code):
    driver, token = chrome("actionability.html")
    with pytest.raises(OpticsError) as refused:
        driver.press_element(selector)
    assert refused.value.code == code
    assert bridge.value(token, "window.clicked || null") is None


def test_press_sends_a_pointer_sequence(bridge, chrome):
    driver, token = chrome("actionability.html")
    driver.press_element("css=#normal")
    assert bridge.value(token, "window.events") == ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]


def test_handle_dialogs_lasts_across_navigation_and_time(bridge, chrome):
    driver, _ = chrome("dialog.html", action_timeout_ms=5000)
    driver.handle_dialogs(True)
    driver.launch_app(bridge.url("dialog.html")[0])
    driver.press_element("css=#ask")
    assert driver.get_text_element("css=#out") == "confirm:true"
    driver.launch_app(bridge.url("dialog.html")[0])
    pass_time(65)
    try:
        driver.press_element("css=#ask")
        assert driver.get_text_element("css=#out") == "confirm:true"
    finally:
        bridge.devtools.dismiss_dialog("dialog.html")


def test_dialog_outside_an_action_fails_fast(bridge, chrome):
    driver, _ = chrome("dialog.html", action_timeout_ms=10000)
    try:
        driver.press_element("css=#to-alert")
        for step in (lambda: driver.get_text_element("css=p"), lambda: driver.press_coordinates(10, 10)):
            started = time.monotonic()
            with pytest.raises(OpticsError, match="Handle Dialogs") as blocked:
                step()
            assert blocked.value.code == Code.E0401
            assert time.monotonic() - started < 3.0
    finally:
        bridge.devtools.dismiss_dialog("dialog-onload.html")


def test_read_logs_keeps_up_with_busy_pages(bridge, chrome):
    driver, _ = chrome("logs.html")
    driver.press_element("css=#first")
    wait_until(lambda: "first-599" in {r["message"] for r in driver.read_logs()}, what="the first batch")
    driver.press_element("css=#second")
    assert wait_until(lambda: "second-599" in {r["message"] for r in driver.read_logs()}, what="the second batch")
    driver.terminate()
    driver.launch_app(bridge.url("logs.html")[0])
    assert driver.read_logs() == []


def test_attached_tab_logs_start_at_attach(bridge, user_tab):
    driver = Chrome({"capabilities": CAPS})
    driver.launch_app()
    try:
        bridge.value(user_tab, "console.log('user-after-attach')")
        messages = wait_until(lambda: {r["message"] for r in driver.read_logs()} & {"user-after-attach", "user-before-attach"}, what="console lines")
        assert messages == {"user-after-attach"}
    finally:
        driver.terminate()


def test_execute_script_on_a_csp_page(chrome):
    driver, _ = chrome("csp.html")
    assert driver.execute_script("document.title") == "CSP Page"


def test_execute_script_reports_a_thrown_error(chrome):
    driver, _ = chrome("form.html")
    with pytest.raises(OpticsError, match="boom") as thrown:
        driver.execute_script("throw new Error('boom')")
    assert thrown.value.code == Code.E0401


@pytest.mark.parametrize("cross_origin", [False, True], ids=["same-origin", "cross-origin"])
def test_trusted_press_inside_an_iframe(bridge, chrome, other_site, cross_origin):
    if cross_origin:
        token = uuid.uuid4().hex[:10]
        inner = f"{other_site}/frame-inner.html"
        driver = Chrome({"capabilities": {**CAPS, "trusted_input": True}})
        driver.launch_app(f"{bridge.site}/frame-xorigin.html?inner={inner}&t={token}")
        wait_until(lambda: bridge.devtools.target(inner, kind="iframe"), what="the frame's own process")
    else:
        driver, token = chrome("frame.html", trusted_input=True)
    try:
        (left, top), _ = ChromeScreen(driver).locate("text=Inner button").bbox()
        assert left >= 300, f"the framed button's box starts at x={left}, inside the frame instead of the page"
        assert top >= 200, f"the framed button's box starts at y={top}, inside the frame instead of the page"
        driver.press_element("text=Inner button")
        wait_until(lambda: bridge.value(token, "window.frameClicks.length + window.topClicks.length"), what="a click")
        assert bridge.value(token, "[window.frameClicks, window.topClicks]") == [[{"trusted": True}], []]
    finally:
        if cross_origin:
            driver.terminate()


def test_rows_and_locators_reach_into_nested_cross_site_iframes(bridge, other_site):
    form = f"{bridge.site}/nested-form.html"
    middle = f"{other_site.replace('127.0.0.1', 'localhost')}/nested-middle.html?inner={quote(form)}"
    driver = Chrome({"capabilities": CAPS})
    driver.launch_app(f"{bridge.site}/nested-outer.html?inner={quote(middle)}")
    screen = ChromeScreen(driver)
    framed = "frame=css=#outer >> frame=css=#inner >> "
    try:
        rows = wait_until(
            lambda: [row for row in screen.get_interactive_elements(compact=True) if row["loc"] == f"{framed}css=#name"],
            what="the framed field's row",
        )
        bounds = rows[0]["bounds"]
        assert bounds["x1"] >= 150, f"a framed row is placed right of both iframes: {bounds}"
        assert bounds["y1"] >= 180, f"a framed row is placed below both iframes: {bounds}"
        driver.enter_text_element(screen.locate(rows[0]["loc"]), "Ada")
        assert driver.select_option(screen.locate(f"{framed}Years of experience"), "4-5 years") is True
        assert driver.get_text_element(screen.locate(f"{framed}css=#years")) == "4-5 years"
        assert driver.get_text_element(screen.locate(f"{framed}css=#name")) == "Ada"
        assert driver.get_text_element(screen.locate(utils.resolve_locator(f"{framed}id:name"))) == "Ada"
        assert driver.get_text_element(screen.locate("css=#name")) == ""
        html, _ = screen.get_page_source()
        assert html.index('id="outer"') < html.index("<optics-frame>") < html.index("Years of experience")
    finally:
        driver.terminate()


def test_trusted_press_on_a_smooth_scrolling_page(bridge, chrome):
    driver, token = chrome("smooth.html", trusted_input=True)
    driver.press_element("css=#far")
    assert wait_until(lambda: bridge.value(token, "window.hits || 0") == 1, timeout=3.0, what="the far button's handler")


def test_hidden_exact_match_does_not_hide_a_visible_one(bridge, chrome):
    driver, token = chrome("duplicates.html")
    driver.press_element("text=Sign in")
    assert bridge.value(token, "location.hash") == "#continue"


def test_typing_sends_key_events(bridge, chrome):
    driver, token = chrome("keys.html")
    driver.enter_text_element("css=#name", "abc")
    assert bridge.value(token, "[ev.keydown, ev.keyup]") == [3, 3]
    driver.enter_text_using_keyboard("xyz")
    assert bridge.value(token, "[ev.keydown, ev.keyup, document.getElementById('name').value]") == [6, 6, "abcxyz"]
    driver.enter_text_using_keyboard(SpecialKey.BACKSPACE)
    driver.enter_text_element("css=#name", SpecialKey.TAB)
    assert bridge.value(token, "[document.getElementById('name').value, document.activeElement.id]") == ["abcxy", "filled"]
    driver.enter_text_element("css=#digits", "a1b2")
    driver.enter_text_element("css=#amount", "-2.5")
    assert bridge.value(token, "[document.getElementById('digits').value, document.getElementById('amount').value]") == ["12", "-2.5"]


@pytest.mark.parametrize(("mode", "left"), [("document", "Z"), ("hash", "abcdefghZ"), ("kept", "abcdefghZ")],
                         ids=["a new document", "the address only", "a navigation that keeps the page"])
def test_trusted_typing_stops_only_when_the_page_is_replaced(bridge, mode, left):
    token = uuid.uuid4().hex[:10]
    driver = Chrome({"capabilities": {**CAPS, "trusted_input": True}})
    driver.launch_app(f"{bridge.site}/type-leave.html?mode={mode}&t={token}")
    try:
        driver.press_element("css=#code")
        driver.enter_text_using_keyboard("abcdefgh")
        if mode == "document":
            wait_until(lambda: "mode=landed" in bridge.value(token, "location.search"), what="the new document")
        driver.enter_text_using_keyboard("Z")
        assert bridge.value(token, "document.getElementById('code').value") == left
    finally:
        driver.terminate()


def test_the_clipboard_is_emptied_when_a_run_that_used_it_ends(bridge, chrome):
    driver, _ = chrome("form.html")
    driver.set_clipboard_text("copied by the run")
    assert driver.get_clipboard_text() == "copied by the run"
    driver.terminate()
    reader, _ = chrome("form.html")
    assert reader.get_clipboard_text() == ""


def test_a_row_inside_shadow_roots_names_only_its_own_element(bridge, chrome):
    driver, token = chrome("shadow.html")
    screen = ChromeScreen(driver)
    locators = {row["text"]: row["loc"] for row in screen.get_interactive_elements(compact=True) if row["loc"]}
    assert set(locators) >= {"Buy First", "Buy Second", "Deep", "One", "Two", "Light twin"}
    for locator in locators.values():
        driver.press_element(screen.locate(locator))
    assert bridge.value(token, "window.pressed") == list(locators)


SHOWN = [
    "css=#top", "css=#clipped", "css=#tall", "css=#boxless", "css=#faded", "css=#inside",
    "frame=css=#near >> css=#inner", "css=#below", "frame=css=#far >> css=#inner",
]


def test_visible_is_what_the_window_shows_now(bridge, chrome):
    driver, token = chrome("shown.html", trusted_input=True)
    screen = ChromeScreen(driver)
    wait_until(lambda: all(screen.check_elements(SHOWN, visible=False)), what="both frames to load")
    assert screen.check_elements(SHOWN, visible=True) == [True, False, True, True, False, False, True, False, False]
    assert screen.locate("css=#faded") is not None
    driver.press_element(screen.locate("css=#agree"))
    driver.press_element(screen.locate("Agree"))
    assert bridge.value(token, "window.agreed") == [True, False]
    driver.press_element(screen.locate("frame=css=#near >> css=#inner"))
    wait_until(lambda: bridge.value(token, "window.frameClicks.length"), what="the press in the scaled frame")
    bridge.value(token, "scrollTo(0, document.documentElement.scrollHeight)")
    assert screen.check_elements(SHOWN, visible=True) == [False] * 7 + [True, True]


def test_appending_to_a_contenteditable(bridge, chrome):
    driver, token = chrome("keys.html")
    bridge.value(token, "document.getElementById('ed').focus()")
    driver.enter_text(" World")
    driver.enter_text("")
    assert bridge.value(token, "[document.getElementById('ed').textContent, ev.edInput]") == ["Hello World", 1]


def _optics(**text_detection: Any):
    from optics_framework.optics import Optics

    config: dict[str, Any] = {
        "driver_sources": [{"chrome": {"enabled": True, "capabilities": CAPS}}],
        "elements_sources": [{"chrome_screen": {"enabled": True}}],
    }
    if text_detection:
        config["text_detection"] = [{name: {"enabled": True}} for name in text_detection]
    return Optics(config)


def test_press_outside_the_area_of_interest_is_refused(bridge):
    url, token = bridge.url("corner.html")
    with _optics() as optics:
        optics.launch_app(url)
        with pytest.raises(OpticsError):
            optics.press_element("css=#corner", aoi_x="0", aoi_y="0", aoi_width="50", aoi_height="50")
    assert _SiteHandler.hits[f"/hit/corner?t={token}"] == 0


def test_swipe_scrolls_without_selecting(bridge, chrome):
    driver, token = chrome("scroll.html")
    driver.swipe(200, 400, "down", 300)
    wait_until(lambda: bridge.value(token, "scrollY") > 0, timeout=3.0, what="the page to scroll")
    assert bridge.value(token, "getSelection().toString()") == ""


def test_swipe_element_scrolls_the_page(bridge, chrome):
    driver, token = chrome("form.html")
    driver.swipe_element("css=#go", "down", 300)
    assert wait_until(lambda: bridge.value(token, "scrollY") > 0, timeout=3.0, what="the page to scroll")


def test_long_press_holds_for_requested_duration(bridge):
    url, token = bridge.url("gestures.html")
    with _optics() as optics:
        optics.launch_app(url)
        optics.long_press_element("css=#hold", duration="0.6")
        state = bridge.value(token, "window.hold")
    assert state["heldMs"] >= 500, f"long press released too early: {state}"
    assert state["down"] is False


@pytest.mark.parametrize("below_the_fold", [False, True], ids=["target in view", "target below the fold of a short page"])
def test_drag_element_moves_card_to_drop_zone(bridge, below_the_fold):
    url, token = bridge.url("gestures.html")
    with _optics() as optics:
        optics.launch_app(url)
        if below_the_fold:
            bridge.value(token, "document.querySelector('.board').style.cssText = 'flex-direction:column;gap:calc(100vh - 150px)'")
            assert bridge.value(token, "document.getElementById('drop').getBoundingClientRect().top > innerHeight")
        optics.drag_element("css=#card", "css=#drop")
        state = bridge.value(token, "window.dragState")
    assert state["started"] is True
    assert state["movesWithButton"] > 0
    assert state["dropped"] is True
    assert state["buttonDown"] is False


def test_control_toggle_blocks_and_resumes_commands(bridge, chrome, cli):
    driver, token = chrome("form.html")
    driver.handle_dialogs(True)
    driver.set_network("offline")
    late, late_url = Chrome({"capabilities": CAPS}), bridge.url("form.html")[0]
    bridge.devtools.evaluate("runtime-worker.js", "setControl(false)", kind="service_worker")
    try:
        wait_until(
            lambda: bridge.client.connections()[0].get("controlEnabled") is False,
            timeout=3.0,
            what="broker to record controlEnabled=False",
        )
        assert "paused" in cli("chrome", "status").stdout
        with pytest.raises(OpticsError, match="Allow Optics") as blocked:
            driver.execute_script("document.title")
        assert blocked.value.code == Code.E0106
        assert bridge.value(token, "fetch(location.href, {cache: 'no-store'}).then(r => r.ok)") is True
        with pytest.raises(OpticsError, match="Allow Optics") as paused:
            late.launch_app(late_url)
        assert paused.value.code == Code.E0102
    finally:
        bridge.devtools.evaluate("runtime-worker.js", "setControl(true)", kind="service_worker")
        wait_until(
            lambda: bridge.client.connections()[0].get("controlEnabled") is True,
            timeout=3.0,
            what="broker to record controlEnabled=True",
        )
    assert driver.execute_script("document.title") == "Optics Chrome E2E"
    driver.press_element("text=Confirm Action")
    assert driver.get_text_element("css=#out") == "confirm:false"
    late.launch_app(late_url)
    try:
        assert late.execute_script("document.title") == "Optics Chrome E2E"
    finally:
        late.terminate()


def test_allowed_origins_blocks_disallowed_origin_and_allows_match(bridge, other_site):
    allowed_url, _ = bridge.url("form.html")
    other_url = f"{other_site}/form.html"
    driver = Chrome({"capabilities": {**CAPS, "allowed_origins": [bridge.site]}})
    try:
        driver.launch_app(allowed_url)
        assert driver.execute_script("document.title") == "Optics Chrome E2E"
        with pytest.raises(OpticsError, match="allowed_origins") as blocked_nav:
            driver.launch_app(other_url)
        assert blocked_nav.value.code == Code.E0401
        open_pages = sorted(p["url"] for p in bridge.devtools.pages())
        with pytest.raises(OpticsError, match="allowed_origins"):
            driver.launch_other_app(f"{bridge.site}/go?to={other_url}")
        assert sorted(p["url"] for p in bridge.devtools.pages()) == open_pages
        driver.execute_script(f"location.href = {other_url!r}")
        wait_until(
            lambda: any(other_url in p["url"] for p in bridge.devtools.pages()),
            timeout=5.0,
            what="redirect to disallowed origin",
        )
        with pytest.raises(OpticsError, match="allowed_origins") as blocked_rpc:
            driver.execute_script("document.title")
        assert blocked_rpc.value.code == Code.E0401
    finally:
        driver.terminate()


def test_ocr_press_while_waiting_is_quick(bridge, monkeypatch):
    if not (REAL_EASYOCR_MODELS / "model").is_dir():
        pytest.skip("EasyOCR models are not downloaded")
    # easyocr reads this once, at import.
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(REAL_EASYOCR_MODELS))
    pytest.importorskip("easyocr")
    url, token = bridge.url("canvas.html")
    with _optics(easyocr=True) as optics:
        optics.launch_app(url)
        assert optics.assert_presence("CANVASWORD", timeout="30") is True
        started = time.monotonic()
        optics.press_element("CANVASWORD")
        elapsed = time.monotonic() - started
    assert elapsed < 3.0, f"pressing an OCR-only word took {elapsed:.1f} s"


def test_exact_text_is_case_sensitive(bridge, chrome):
    driver, token = chrome("duplicates.html")
    with pytest.raises(OpticsError, match="Save") as missing:
        driver.press_element('text="Save"')
    assert missing.value.code == Code.E0201
    assert bridge.value(token, "window.capsClicks || 0") == 0


def test_percentage_press_repeats_as_separate_clicks(bridge, chrome):
    driver, token = chrome("full.html")
    driver.press_percentage_coordinates(50, 50, repeat=12)
    assert bridge.value(token, "window.details") == list(range(1, 13))


def test_key_combo_selects_all(bridge, chrome):
    driver, token = chrome("keys.html")
    bridge.value(token, "(() => { const f = document.getElementById('filled'); f.focus(); f.setSelectionRange(5, 5); })()")
    driver.press_keycode("meta+a" if sys.platform == "darwin" else "ctrl+a")
    selection = "(() => { const f = document.getElementById('filled'); return [f.selectionStart, f.selectionEnd]; })()"
    assert bridge.value(token, selection) == [0, 5]


def test_quitting_the_browser_clears_status(fresh_bridge, cli):
    _stop_chromium(fresh_bridge.chrome)
    wait_until(lambda: not fresh_bridge.client.connections(), timeout=2.0, what="the broker to drop the quit browser")
    status = json.loads(cli("chrome", "status", "--json").stdout)
    assert status["connected_count"] == 0


def test_slow_navigation_click_runs_once(bridge, chrome):
    driver, token = chrome("slow.html")
    driver.press_element("css=#slow")
    assert _SiteHandler.hits[f"/slow-target?t={token}"] == 1


def test_extension_backs_off_when_the_host_is_missing(chromium_binary, site):
    with running_bridge(chromium_binary, site, with_host=False) as bridge:
        worker = "runtime-worker.js"
        bridge.devtools.evaluate(worker, COUNT_CONNECT_CALLS, kind="service_worker")
        pass_time(20)
        attempts = bridge.devtools.evaluate(worker, "self.__opticsConnectCalls.length", kind="service_worker")
    assert attempts <= 6, f"{attempts} native host connection attempts in 20 s"


def test_run_project_with_chrome_and_chrome_screen(bridge, tmp_path):
    url, _ = bridge.url("form.html")
    project = tmp_path / "chrome_suite"
    for folder in ("test_cases", "modules", "test_data"):
        (project / folder).mkdir(parents=True)
    (project / "config.yaml").write_text(
        "driver_sources:\n  - chrome:\n      enabled: true\n      capabilities:\n        auto_launch: false\n"
        "elements_sources:\n  - chrome_screen:\n      enabled: true\n",
        encoding="utf-8",
    )
    (project / "test_data" / "elements.csv").write_text("Element_Name,Element_ID\nSearch,css=#search\nSubmitBtn,text=Submit\n", encoding="utf-8")
    (project / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        f"Open Fixture,Launch App,{url}\n"
        "Run Form,Enter Text,${Search},suite-run\n"
        "Run Form,Press Element,${SubmitBtn}\n"
        "Run Form,Assert Presence,ran:suite-run:free,5\n"
        "Close Tab,Close And Terminate App\n",
        encoding="utf-8",
    )
    (project / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step\nSuite Setup,Open Fixture\nChrome Bridge Smoke,Run Form\nSuite Teardown,Close Tab\n",
        encoding="utf-8",
    )
    assert run_project(str(project), use_printer=False) is True


# Wait For Response reads the shop's network page, which the Playwright and Selenium journeys read too, through the
# extension's debugger session on the tab.
NETWORK_CAPS = {**CAPS, "capture_responses": True}
SHOP_SEARCH = "css=label input"


def _network_config(caps: dict[str, Any]) -> dict[str, Any]:
    return {
        "driver_sources": [{"chrome": {"enabled": True, "capabilities": caps}}],
        "elements_sources": [{"chrome_screen": {"enabled": True}}],
    }


def _network_suite(folder: pathlib.Path, shop: str, steps: list[str], caps: dict[str, Any] | None = None) -> str:
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Shop,Launch App,{shop}/network.html",
        *(f"Journey,{step}" for step in steps),
        "Close Shop,Close And Terminate App",
    ]
    files = {
        "config.yaml": json.dumps(_network_config({**NETWORK_CAPS, **(caps or {})})),
        "test_cases/test_cases.csv": "test_case,test_step\nSuite Setup,Open Shop\nShop,Journey\nSuite Teardown,Close Shop\n",
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": f"Element_Name,Element_ID\nsearch_field,{SHOP_SEARCH}\n",
    }
    for name, content in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(content, encoding="utf-8")
    return str(folder)


def _step(keyword: str, *params: str) -> str:
    row = io.StringIO()
    csv.writer(row).writerow([keyword, *params])
    return row.getvalue().rstrip("\r\n")


def _wait_failure(project: str) -> str:
    report = ET.parse(pathlib.Path(project, "execution_output", "junit_output.xml")).getroot()  # nosec B314
    failure = report.find("testsuite/testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    return failure.get("message", "")


@pytest.mark.parametrize("fenced", [False, True], ids=["any origin", "allowed_origins"])
def test_a_journey_waits_for_the_responses_its_launch_and_presses_cause(bridge, tmp_path, shop, fenced):
    project = _network_suite(tmp_path, shop, [
        # The page fetches /api/orders itself on arrival (n=1): Launch App caused that request.
        "Wait For Response,**/api/orders*,GET,200,path=$.n,condition=$ == 1",
        "Press Element,Load orders",
        "Wait For Response,**/api/orders*,GET,200,path=$.n,condition=$ == 2,store_as=order",
        """Evaluate,${kept},'"n": 2' in '${order}'""",
        "Assert Equality,${kept},True",
        "Press Element,Load legacy",
        "Wait For Response,/api/legacy,path=$.name,condition=$ == 'café'",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=500,timeout=5",
    ], {"allowed_origins": [shop]} if fenced else None)

    assert run_project(project, use_printer=False) is True
    # Close And Terminate App lets go of the tab's debugger, so Chrome's debugging bar goes away.
    assert bridge.client.request("cdp.health", {}, timeout_s=5.0)["pinnedTabs"] == []


@pytest.mark.parametrize(("steps", "missed"), [
    ([
        "Press Element,Load broken",
        "Assert Presence,Loaded broken",
        "Press Element,Load orders",
        "Wait For Response,/api/orders,path=$.n,condition=$ == 2",
    ], "/api/fail"),
    # The held order answers only once the search field's input releases it, so its request is in flight at the action.
    ([
        _step("Execute Script", "window.heldOrder = fetch('/api/ordered/held').then(response => response.text()); return true;"),
        "Enter Text,${search_field},tea",
        "Assert Presence,Loaded fresh",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fresh'",
    ], "/api/ordered/held"),
], ids=["answered before the action", "in flight at the action"])
def test_a_response_to_a_request_from_before_the_last_action_is_not_claimed(bridge, tmp_path, shop, steps, missed):
    project = _network_suite(tmp_path, shop, [*steps, f"Wait For Response,{missed},timeout=1"])

    assert run_project(project, use_printer=False) is False
    assert f"No response to '{missed}' came within 1s" in _wait_failure(project)


def test_a_wait_names_the_method_and_status_it_wanted_and_the_response_it_saw(bridge, tmp_path, shop):
    project = _network_suite(tmp_path, shop, [
        "Press Element,Load broken",
        "Wait For Response,/api/fail,POST,status=200,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _wait_failure(project)
    assert "No POST 200 response to '/api/fail' came within 1s" in failure
    assert f"GET 500 {shop}/api/fail" in failure


def test_a_secret_in_a_response_never_reaches_the_report(bridge, tmp_path, shop):
    project = _network_suite(tmp_path, shop, [
        "Press Element,Load my orders",
        "Wait For Response,/api/orders,path=$.n,store_as=mine",
        "Evaluate,${leaked},'c00kie' in '${mine}'",
        "Assert Equality,${leaked},False",
        # The timeout lists the responses to the requests after the last action: this one's URL holds the ticket.
        "Press Element,Load my orders",
        "Assert Presence,Loaded my orders",
        "Wait For Response,/never,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    assert f"GET 200 {shop}/api/orders" in _wait_failure(project)
    report = pathlib.Path(project, "execution_output", "junit_output.xml").read_text(encoding="utf-8")
    assert TICKET not in report
    assert COOKIE not in report


def test_without_capture_responses_a_wait_names_the_capability_and_is_not_offered(bridge, shop):
    driver = Chrome({"capabilities": CAPS})
    driver.launch_app(f"{shop}/network.html")
    try:
        driver.press_element("text=Load orders")
        with pytest.raises(OpticsError) as refused:
            driver.wait_for_response("/api/orders", None, None, 1)
        offered = driver.supports("wait_for_response")
    finally:
        driver.terminate()

    assert (offered, refused.value.code) == (False, Code.E0105)
    assert "capture_responses: true" in str(refused.value)


def test_a_run_on_the_users_tab_hands_it_back_without_its_debugger(bridge, user_tab):
    driver = Chrome({"capabilities": {**NETWORK_CAPS, "tab": "active"}})
    driver.launch_app()
    try:
        driver.execute_script("fetch('/user.html?again')")
        assert driver.wait_for_response("/user.html?again", "GET", 200, 5)["status"] == 200
        driver.set_network("offline")
        held = bridge.client.request("cdp.health", {}, timeout_s=5.0)["pinnedTabs"]
    finally:
        driver.terminate()

    assert len(held) == 1
    assert bridge.client.request("cdp.health", {}, timeout_s=5.0)["pinnedTabs"] == []
    assert bridge.devtools.target(user_tab) is not None
    assert bridge.value(user_tab, "fetch(location.href, {cache: 'no-store'}).then(r => r.ok)") is True


def _network_pinned(bridge: Bridge) -> bool:
    return bridge.devtools.evaluate(
        "runtime-worker.js", "[...debuggerSessions.values()].some((session) => session.networkPinned)", kind="service_worker")


def test_a_pause_lets_go_of_the_capture_on_the_users_tab(bridge, user_tab):
    """A run cannot hand the tab back while the profile is paused, so the pause ends the capture itself."""
    driver = Chrome({"capabilities": {**NETWORK_CAPS, "tab": "active"}})
    driver.launch_app()
    try:
        driver.execute_script("fetch('/user.html?again')")
        driver.wait_for_response("/user.html?again", "GET", 200, 5)
        assert _network_pinned(bridge) is True
        bridge.devtools.evaluate("runtime-worker.js", "setControl(false)", kind="service_worker")
        wait_until(lambda: _network_pinned(bridge) is False, timeout=3.0, what="the pause to end the tab's capture")
    finally:
        bridge.devtools.evaluate("runtime-worker.js", "setControl(true)", kind="service_worker")
        driver.terminate()


# Chrome reads its clock for the arm, and answers 800 ms later: a request the page starts meanwhile began after the arm.
SLOW_CLOCK = """(() => {
  self.opticsSend = cdpSend;
  cdpSend = async (target, method, params) => {
    const result = await self.opticsSend(target, method, params);
    if (method === 'Performance.getMetrics') await delay(800);
    return result;
  };
})()"""


# Chrome turns the Network domain on for the tab's first arm, and answers 800 ms later.
SLOW_ENABLE = """(() => {
  self.opticsSend = cdpSend;
  cdpSend = async (target, method, params) => {
    const result = await self.opticsSend(target, method, params);
    if (method === 'Network.enable') {
      self.opticsEnabling = true;
      await delay(800);
    }
    return result;
  };
})()"""


@pytest.mark.parametrize("resume", [False, True], ids=["stays paused", "resumed before arm finishes"])
def test_a_pause_while_a_launch_arms_its_tab_leaves_no_capture(bridge, shop, resume):
    driver = Chrome({"capabilities": NETWORK_CAPS})
    bridge.devtools.evaluate("runtime-worker.js", SLOW_ENABLE, kind="service_worker")
    outcome: list[OpticsError] = []

    def launch() -> None:
        try:
            driver.launch_app(f"{shop}/network.html")
        except OpticsError as error:
            outcome.append(error)

    try:
        launching = threading.Thread(target=launch)
        launching.start()
        wait_until(lambda: bridge.devtools.evaluate("runtime-worker.js", "self.opticsEnabling === true", kind="service_worker"),
                   timeout=10.0, what="the launch to arm its tab")
        bridge.devtools.evaluate("runtime-worker.js", "setControl(false)", kind="service_worker")
        if resume:
            bridge.devtools.evaluate("runtime-worker.js", "setControl(true)", kind="service_worker")
        launching.join(timeout=10)
        kept = bridge.devtools.evaluate(
            "runtime-worker.js", "[...tabStates.values()].some((state) => state.network)", kind="service_worker")
        pinned = _network_pinned(bridge)
        refused = None
        if resume and not outcome:
            with pytest.raises(OpticsError) as err:
                driver.wait_for_response("/api/orders", None, None, 1)
            refused = err.value.code
    finally:
        bridge.devtools.evaluate("runtime-worker.js", "self.opticsEnabling = false; cdpSend = self.opticsSend; setControl(true)", kind="service_worker")
        driver.terminate()

    assert (kept, pinned) == (False, False)
    if resume:
        assert refused == Code.E0105
    else:
        assert len(outcome) == 1


def test_a_request_that_starts_while_an_action_arms_the_tab_counts(bridge, shop):
    driver = Chrome({"capabilities": NETWORK_CAPS})
    driver.launch_app(f"{shop}/network.html")
    bridge.devtools.evaluate("runtime-worker.js", SLOW_CLOCK, kind="service_worker")
    try:
        driver.execute_script("setTimeout(() => fetch('/api/orders?during'), 300)")
        # The next action arms the tab again; the page's fetch starts while that arm waits for Chrome's clock.
        driver.execute_script("return 1")
        response = driver.wait_for_response("/api/orders?during", "GET", 200, 5)
    finally:
        bridge.devtools.evaluate("runtime-worker.js", "cdpSend = self.opticsSend", kind="service_worker")
        driver.terminate()

    assert response["url"].endswith("/api/orders?during")


@pytest.mark.parametrize("by_action", [True, False], ids=["an action leaves the list", "the page leaves the list"])
def test_a_tab_keeps_none_of_what_it_sends_outside_allowed_origins(bridge, shop, by_action):
    away = shop.replace("127.0.0.1", "localhost")
    driver = Chrome({"capabilities": {**NETWORK_CAPS, "allowed_origins": [shop]}})
    driver.launch_app(f"{shop}/network.html")
    try:
        leave = f"location.href = '{away}/network.html'"
        if by_action:
            driver.execute_script(leave)
        else:
            # Only the launch armed the tab.
            bridge.devtools.evaluate(f"{shop}/network.html", leave)
        # Outside the list the page sends a request, then goes back; no action arms the tab again in between.
        bridge.devtools.evaluate(f"{away}/network.html", "fetch('/api/orders?away').then((r) => r.text()).then(() => 1)")
        bridge.devtools.evaluate(f"{away}/network.html", f"location.href = '{shop}/network.html'")
        bridge.devtools.evaluate(f"{shop}/network.html", "fetch('/api/orders?home').then((r) => r.text()).then(() => 1)")
        home = driver.wait_for_response("/api/orders?home", "GET", 200, 5)
        with pytest.raises(OpticsError) as away_wait:
            driver.wait_for_response("/api/orders?away", None, None, 2)
    finally:
        driver.terminate()

    assert home["url"].endswith("/api/orders?home")
    assert (away_wait.value.code, "allowed_origins" in str(away_wait.value)) == (Code.E0401, False)


@pytest.fixture
def orders_sdk(bridge, shop):
    from optics_framework.optics import Optics

    with Optics(_network_config(NETWORK_CAPS)) as sdk:
        sdk.launch_app(f"{shop}/network.html")
        yield sdk


def test_sdk_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk):
    network_checks.check_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk)


def test_sdk_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk):
    network_checks.check_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk, SHOP_SEARCH)


def test_sdk_failed_conversion_keeps_the_matched_value_private(orders_sdk):
    network_checks.check_failed_conversion_keeps_the_matched_value_private(orders_sdk, SHOP_SEARCH)


def test_a_mock_answers_a_request_until_the_mocks_are_cleared(orders_sdk):
    network_checks.check_a_mock_answers_a_request_until_the_mocks_are_cleared(orders_sdk)


# The page tells what it sees itself: a second debugger on the tab would end what the run holds on it.
REACHES_ITS_SERVER = "fetch(location.href, {cache: 'no-store'}).then(() => true, () => false)"
DARK = "return matchMedia('(prefers-color-scheme: dark)').matches"
PASSKEY = """const key = {challenge: new Uint8Array(16), userVerification: 'required'};
const made = await navigator.credentials.create({publicKey: {...key, rp: {name: 'Shop'},
  user: {id: new Uint8Array(8), name: 'ada', displayName: 'Ada'}, pubKeyCredParams: [{type: 'public-key', alg: -7}],
  authenticatorSelection: {residentKey: 'required'}}});
return (await navigator.credentials.get({publicKey: key})).id === made.id;"""


def test_a_run_goes_offline_changes_its_screen_and_signs_in_with_a_passkey(bridge, other_site, user_tab):
    driver = Chrome({"capabilities": CAPS})
    # Chrome gives no passkey to a page whose host is an IP address, so the run is on the localhost site.
    driver.launch_app(f"{other_site}/scroll.html")
    try:
        driver.set_network("offline")
        offline = driver.execute_script(f"return {REACHES_ITS_SERVER}"), bridge.value(user_tab, REACHES_ITS_SERVER)
        driver.set_network("online")
        online = driver.execute_script(f"return {REACHES_ITS_SERVER}")

        size, dark = driver.get_window_size(), driver.execute_script(DARK)
        seen = []
        for change, look in (
            (ScreenChange.VIEWPORT, driver.get_window_size),
            (ScreenChange.COLOR_SCHEME, lambda: driver.execute_script(DARK)),
            (ScreenChange.SCROLL, lambda: driver.execute_script("return scrollY > 0")),
        ):
            undo = driver.vary_screen(change, (500, 700))
            seen.append(look())
            undo()
        # A second viewport hold before undo updates the size rather than keeping the first one.
        undo_first = driver.vary_screen(ScreenChange.VIEWPORT, (500, 700))
        undo_second = driver.vary_screen(ScreenChange.VIEWPORT, (640, 480))
        resized_twice = driver.get_window_size()
        undo_second()
        undo_first()
        restored = driver.get_window_size(), driver.execute_script(DARK), driver.execute_script("return scrollY")

        driver.use_virtual_authenticator()
        signed_in = driver.execute_script(f"return (async () => {{ {PASSKEY} }})()")
    finally:
        driver.terminate()

    assert (offline, online) == ((False, True), True)
    assert seen == [{"width": 500, "height": 700}, not dark, True]
    assert resized_twice == {"width": 640, "height": 480}
    assert restored == (size, dark, 0)
    assert signed_in is True


@network_checks.decoded_sizes
def test_decoded_size_controls_response_capture(orders_sdk, route, expected):
    network_checks.check_decoded_size_controls_response_capture(orders_sdk, route, expected)


KILLED_RUN = """import sys
from optics_framework.engines.drivers.chrome import Chrome
driver = Chrome({"capabilities": {"auto_launch": False}})
driver.launch_app()
driver.set_network("offline")
print(driver.execute_script("return fetch(location.href, {cache: 'no-store'}).then(() => true, () => false)"), flush=True)
sys.stdin.read()
"""


def test_a_killed_run_leaves_nothing_on_the_tab_of_the_user(bridge, user_tab):
    run = subprocess.Popen([sys.executable, "-c", KILLED_RUN], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)  # nosec B603
    with run:
        assert run.stdout.readline().strip() == "False"
        run.kill()
    wait_until(lambda: bridge.client.request("cdp.health", {}, timeout_s=5)["pinnedTabs"] == [], timeout=15.0, what="the tab to be handed back")
    assert bridge.value(user_tab, REACHES_ITS_SERVER) is True


@pytest.mark.parametrize("capture", [False, True], ids=["alone", "while its response capture ends"])
def test_a_tab_handed_back_while_dialogs_are_being_armed_is_free_for_the_next_run(bridge, user_tab, capture):
    tab = {"tabId": bridge.client.request("tabs.active", {}, timeout_s=5)["tab"]["id"]}
    pinned = f"debuggerSessions.get({tab['tabId']})?.pinned"
    if capture:
        bridge.client.request("network.arm", tab, timeout_s=10)
    # a busy page answers none of the commands that the killed run left behind
    bridge.value(user_tab, "setTimeout(() => { const until = Date.now() + 1000; while (Date.now() < until); })")
    with ThreadPoolExecutor(2) as pool:
        arming = pool.submit(bridge.client.request, "dialog.arm", {**tab, "accept": True}, timeout_s=10)
        wait_until(lambda: bridge.devtools.evaluate("runtime-worker.js", pinned, "service_worker"), what="the arm to begin")
        asked_first = pool.submit(bridge.client.request, "tabs.disown", tab, timeout_s=10)
        wait_until(lambda: not bridge.devtools.evaluate("runtime-worker.js", pinned, "service_worker"), what="the hand-back to begin")
        # the broker asks again when the first answer is late
        bridge.client.request("tabs.disown", tab, timeout_s=10)
        bridge.client.request("dialog.arm", {**tab, "accept": True}, timeout_s=10)
        asked_first.result(timeout=10)
        with pytest.raises(BridgeError, match="handed back"):
            arming.result(timeout=10)
    assert bridge.client.request("cdp.health", {}, timeout_s=5)["pinnedTabs"] == [tab["tabId"]]
    bridge.client.request("tabs.disown", tab, timeout_s=10)
    assert bridge.client.request("cdp.health", {}, timeout_s=5)["attachedTabs"] == []


# the first three calls are still looking their tab up when the hand-back comes
SLOW_LOOKUPS = """(() => {
  const look = chrome.tabs.get;
  let slow = 3;
  chrome.tabs.get = async (id) => {
    slow -= 1;
    if (slow >= 0) await delay(300);
    return look.call(chrome.tabs, id);
  };
  globalThis.undoLookup = () => { chrome.tabs.get = look; };
})()"""
LATE_CALLS = """(async () => {
  const late = [['cdp.hold', {key: 'network', commands: []}], ['network.arm', {}], ['dialog.arm', {accept: true}]]
    .map(([method, params]) => dispatch({method, params: {...params, tabId: %d}}));
  await dispatch({method: 'tabs.disown', params: {tabId: %d}});
  return (await Promise.allSettled(late)).map(({reason}) => reason?.code);
})()"""


def test_what_a_killed_run_asked_for_before_its_tab_was_handed_back_is_refused(bridge, user_tab):
    tab_id = bridge.client.request("tabs.active", {}, timeout_s=5)["tab"]["id"]
    bridge.devtools.evaluate("runtime-worker.js", SLOW_LOOKUPS, "service_worker")
    try:
        refused = bridge.devtools.evaluate("runtime-worker.js", LATE_CALLS % (tab_id, tab_id), "service_worker")
    finally:
        bridge.devtools.evaluate("runtime-worker.js", "undoLookup()", "service_worker")
    assert refused == ["no_tab"] * 3
    assert bridge.client.request("cdp.health", {}, timeout_s=5)["attachedTabs"] == []
    # a call that comes after the hand-back is the next run's
    bridge.client.request("dialog.arm", {"tabId": tab_id, "accept": True}, timeout_s=10)
    assert bridge.client.request("cdp.health", {}, timeout_s=5)["pinnedTabs"] == [tab_id]
    bridge.client.request("tabs.disown", {"tabId": tab_id}, timeout_s=10)


# the tab is handed back while its first page is still on the way, before the holds go on
DISOWNED_NEW_TAB = """(async () => {
  const create = chrome.tabs.create;
  let made;
  chrome.tabs.create = async (options) => {
    made = await create.call(chrome.tabs, options);
    queueMicrotask(() => { void releaseTab(made.id); });
    return made;
  };
  try {
    const params = {url: '%s/user.html', active: false, holds: [{key: 'network', commands: []}]};
    const reason = await dispatch({method: 'tabs.create', params}).then(() => null, (error) => error.code);
    const open = await chrome.tabs.get(made.id).then(() => true, () => false);
    return {id: made.id, outcome: [reason, open, debuggerSessions.has(made.id)]};
  } finally {
    chrome.tabs.create = create;
  }
})()"""


def test_a_new_tab_handed_back_before_it_is_set_up_stays_open_and_takes_no_hold(bridge, user_tab):
    made = bridge.devtools.evaluate("runtime-worker.js", DISOWNED_NEW_TAB % bridge.site, "service_worker")
    bridge.client.request("tabs.disown", {"tabId": made["id"]}, timeout_s=10)
    bridge.client.request("tabs.close", {"tabId": made["id"]}, timeout_s=10)
    assert made["outcome"] == ["no_tab", True, False]
