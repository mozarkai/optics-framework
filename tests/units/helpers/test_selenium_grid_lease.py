"""optics execute --on with an entry that leases browser sessions from a Selenium Grid 4, run through the real pool.

A local server answers as a Grid's router does: ``/status`` lists each node, its ``maxSessions`` and its slots, each slot
with its stereotype and the session it runs; a new session takes a free slot of a node that is UP, has room and fits the
browser it asks for, and otherwise waits in the Grid's queue. Whatever the Grid holds:
- the pool never asks for a session the Grid has no fitting slot for, so none waits in its queue;
- every session a device opened is ended, by the device or by the pool, also when the device's process is killed;
- a browser no node offers, or credentials the Grid turns down, refuse the device before any session.
"""
import base64
import html
import json
import multiprocessing
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

import pytest

from optics_framework.common.config_handler import DeviceEntry
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper.device_pool import run_pool
from optics_framework.helper.leases import provider_for

pytestmark = pytest.mark.black_box

CHROME = {"browserName": "chrome", "platformName": "linux", "browserVersion": "131.0"}
FIREFOX = {"browserName": "firefox", "platformName": "linux", "browserVersion": "133.0"}


def node(*slots, max_sessions=1, availability="UP", busy=()):
    """A node of the Grid: ``slots`` are their stereotypes; ``busy`` slots run sessions of another run."""
    return {"slots": list(slots), "maxSessions": max_sessions, "availability": availability, "busy": set(busy)}


class Grid:
    """The Grid's nodes and the sessions this run opened on them."""

    def __init__(self, *nodes, password=None):
        self.nodes = list(nodes)
        self.password = password
        self.sessions: dict[str, tuple[int, int]] = {}
        self.ended: list[str] = []
        self.count = self.most = self.queued = self.killed = 0
        # A command whose path ends this way kills the device that sent it, which then never ends its own session.
        self.kill_on = None
        # After this many reads of /status, each read waits for ``status_released`` before the Grid answers.
        self.held_status_after = None
        self.statuses = 0
        self.status_released = threading.Event()
        self.lock = threading.Condition()

    def _holder(self, n, s):
        held = next((session for session, where in self.sessions.items() if where == (n, s)), None)
        return held or ("another-run" if s in self.nodes[n]["busy"] else None)

    def status(self):
        with self.lock:
            nodes = [{
                "id": f"node-{n}", "uri": f"http://10.0.0.{n + 2}:5555", "maxSessions": entry["maxSessions"],
                "availability": entry["availability"], "heartbeatPeriod": 60000, "version": "4.27.0",
                "osInfo": {"arch": "amd64", "name": "Linux", "version": "6.8"},
                "slots": [{"id": {"hostId": f"node-{n}", "id": f"slot-{s}"}, "lastStarted": "1970-01-01T00:00:00Z",
                           "session": {"sessionId": holder, "capabilities": stereotype, "stereotype": stereotype}
                           if (holder := self._holder(n, s)) else None,
                           "stereotype": stereotype} for s, stereotype in enumerate(entry["slots"])],
            } for n, entry in enumerate(self.nodes)]
        return {"value": {"ready": True, "message": "Selenium Grid ready.", "nodes": nodes}}

    def _free_slot(self, browser):
        for n, entry in enumerate(self.nodes):
            taken = [s for s in range(len(entry["slots"])) if self._holder(n, s)]
            if entry["availability"] != "UP" or len(taken) >= entry["maxSessions"]:
                continue
            for s, stereotype in enumerate(entry["slots"]):
                if s not in taken and stereotype.get("browserName") == browser:
                    return n, s
        return None

    def open(self, browser):
        with self.lock:
            if self._free_slot(browser) is None:
                self.queued += 1
            self.lock.wait_for(lambda: self._free_slot(browser) is not None, timeout=30)
            where = self._free_slot(browser)
            if where is None:
                return None
            self.count += 1
            session = f"s{self.count}"
            self.sessions[session] = where
            self.most = max(self.most, len(self.sessions))
            return session

    def end(self, session):
        with self.lock:
            known = self.sessions.pop(session, None) is not None
            self.ended.append(session)
            self.lock.notify_all()
            return known


class GridHandler(BaseHTTPRequestHandler):
    def _reply(self, status, body):
        payload = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _signed_in(self, grid):
        wanted = "Basic " + base64.b64encode(f"tester:{grid.password}".encode()).decode()
        return grid.password is None or self.headers.get("Authorization") == wanted

    def _open(self, grid, raw):
        asked = json.loads(raw or b"{}").get("capabilities", {}).get("alwaysMatch", {})
        session = grid.open(asked.get("browserName"))
        if session is None:
            return self._reply(500, {"value": {"error": "session not created", "message": "timed out in the queue"}})
        return self._reply(200, {"value": {"sessionId": session, "capabilities": dict(asked)}})

    def _end(self, grid):
        if grid.end(self.path.split("/")[2]):
            return self._reply(200, {"value": None})
        return self._reply(404, {"value": {"error": "invalid session id", "message": "Session not started or terminated"}})

    @staticmethod
    def _kill(grid):
        # The pool's device processes are this process's children.
        for device in multiprocessing.active_children():
            device.kill()
            grid.killed += 1

    def _answer(self):
        grid = self.server.grid
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path
        if not self._signed_in(grid):
            return self._reply(401, "Unauthorized")
        if self.command == "GET" and path == "/status":
            grid.statuses += 1
            if grid.held_status_after is not None and grid.statuses > grid.held_status_after:
                grid.status_released.wait(30)
            return self._reply(200, grid.status())
        if self.command == "POST" and path == "/session":
            return self._open(grid, raw)
        if self.command == "DELETE" and path.startswith("/session/") and path.count("/") == 2:
            return self._end(grid)
        if grid.kill_on and path.endswith(grid.kill_on):
            return self._kill(grid)
        return self._reply(200, {"value": None})

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *args):
        pass


class DownStatusHandler(BaseHTTPRequestHandler):
    """A ``lease.api`` whose ``/status`` answers HTTP 503."""

    def do_GET(self):
        self.send_response(503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def _server(grid, handler=GridHandler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.grid = grid
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server


@pytest.fixture
def pool(tmp_path):
    """Run ``cases`` test cases split over ``web``, an entry that leases ``count`` browsers from ``grid``."""
    servers = []

    def run(grid, count, browser="chrome", password=None, wait_s=60, cases=4, steps=("Launch App", "Sleep,1"), url=None):
        if url is None:
            server = _server(grid)
            servers.append(server)
            credentials = f"tester:{password}@" if password is not None else ""
            url = f"http://{credentials}127.0.0.1:{server.server_port}"
        (tmp_path / "config.yaml").write_text(
            "devices:\n  web:\n"
            f"    lease: {{provider: selenium_grid, count: {count}, wait_s: {wait_s}}}\n"
            "    driver_sources:\n"
            f"      - selenium: {{enabled: true, url: '{url}', capabilities: {{browserName: {browser}}}}}\n")
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\n" + "".join(f"Case {n},Visit\n" for n in range(cases)))
        (tmp_path / "modules.csv").write_text(
            "module_name,module_step,param_1\n" + "".join(f"Visit,{step}\n" for step in steps))
        passed = run_pool(str(tmp_path), ["web"], split=True, use_printer=False)
        root = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
        results = {(case.get("name"), case.get("status")) for case in root.iter("testcase")}
        codes = {problem.get("code") for problem in root.iter() if problem.get("code")}
        return passed, results, codes

    yield run
    for server in servers:
        server.shutdown()


@pytest.mark.parametrize("nodes", [
    # Room for three browsers at once: the pool starts three of four devices, and the fourth when one ends.
    (node(CHROME, CHROME, FIREFOX, max_sessions=2), node(CHROME, max_sessions=1)),
    # One chrome slot is another run's, one node is down, and a node's maxSessions caps its two free slots at one.
    (node(CHROME, CHROME, busy={0}, max_sessions=2), node(CHROME, CHROME, availability="DOWN"),
     node(CHROME, CHROME, FIREFOX)),
], ids=["room for three", "busy, down and capped slots"])
def test_the_pool_leases_only_the_grid_slots_that_fit_and_ends_every_session(pool, nodes):
    grid = Grid(*nodes)
    passed, results, codes = pool(grid, 4)
    assert (passed, results, codes) == (True, {(f"Case {n}", "PASS") for n in range(4)}, set())
    assert (grid.queued, grid.sessions) == (0, {})
    assert 2 <= grid.most <= 3


@pytest.mark.parametrize(("browser", "password", "code", "says"), [
    # No node offers Edge: the refusal names what the nodes do offer.
    ("MicrosoftEdge", None, "E0108", "Its slots offer chrome 131.0 linux, firefox 133.0 linux."),
    # The Grid compares browserName exactly, and its stereotypes say chrome.
    ("Chrome", None, "E0108", "has no slot that fits browserName 'Chrome'"),
    ("chrome", "wrong", "E0102", "turned down the user and password of the driver's url (HTTP 401)"),
    ("chrome", None, "E0102", "put them in the driver's url, as user:password@ before its host (HTTP 401)"),
], ids=["a browser no node offers", "browserName in another case", "credentials refused", "credentials missing"])
def test_a_device_the_grid_cannot_serve_is_refused_before_any_session(pool, tmp_path, browser, password, code, says):
    grid = Grid(node(CHROME, CHROME, FIREFOX, max_sessions=3), password="secret" if code == "E0102" else None)
    passed, _, codes = pool(grid, 2, browser=browser, password=password)
    assert (passed, codes, grid.count) == (False, {code}, 0)
    assert says in html.unescape((tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8"))


def test_a_device_on_a_grid_that_does_not_answer_is_refused_with_why(pool, tmp_path):
    with ThreadingHTTPServer(("127.0.0.1", 0), GridHandler) as closed:
        url = f"http://127.0.0.1:{closed.server_port}"
    started = time.monotonic()
    passed, _, codes = pool(None, 1, wait_s=1, cases=1, url=url)
    assert (passed, codes, time.monotonic() - started < 60) == (False, {"E0102"}, True)
    assert "its /status did not answer" in (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")


def test_credentials_in_the_hub_url_reach_the_grid(pool):
    grid = Grid(node(CHROME, max_sessions=1), password="secret")
    passed, results, codes = pool(grid, 1, password="secret", cases=2)
    assert (passed, results, codes, grid.sessions) == (True, {("Case 0", "PASS"), ("Case 1", "PASS")}, set(), {})


@pytest.mark.parametrize("firefox_wait", [4, 0], ids=["firefox waits", "firefox does not wait"])
def test_an_entry_whose_browser_has_a_free_slot_starts_while_another_entry_on_the_grid_waits(tmp_path, firefox_wait):
    """Entries on one Grid share its polls, but a slot fits one browser and not another: chrome, whose only slot is
    another run's, neither holds firefox back nor starts its wait, which a firefox entry that does not wait shows."""
    grid = Grid(node(CHROME, busy={0}), node(FIREFOX))
    server = _server(grid)
    url = f"http://127.0.0.1:{server.server_port}"
    waits = {"chrome": 4, "firefox": firefox_wait}
    (tmp_path / "config.yaml").write_text("devices:\n" + "".join(
        f"  {browser}:\n    lease: {{provider: selenium_grid, count: 1, wait_s: {waits[browser]}}}\n    driver_sources:\n"
        f"      - selenium: {{enabled: true, url: '{url}', capabilities: {{browserName: {browser}}}}}\n"
        for browser in ("chrome", "firefox")))
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCase 0,Visit\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nVisit,Launch App\n")
    try:
        run_pool(str(tmp_path), ["chrome", "firefox"], use_printer=False)
    finally:
        server.shutdown()
    root = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    results = sorted((case.get("classname").rpartition(" on ")[2], case.get("status")) for case in root.iter("testcase"))
    codes = {problem.get("code") for problem in root.iter() if problem.get("code")}
    assert (results, codes) == ([("chrome", "ERROR"), ("firefox", "PASS")], {"E0107"})
    assert (grid.count, grid.queued, grid.sessions) == (1, 0, {})


def test_each_entry_on_a_grid_is_refused_with_why_it_waited(tmp_path):
    """Entries on one Grid poll in turn, and each is refused for what its own polls saw: firefox, whose only slot is
    another run's, as busy, though the last poll before its wait ends is chrome's, whose lease.api answers HTTP 503."""
    grid = Grid(node(FIREFOX, busy={0}))
    # The check and firefox's first poll read the Grid; a later read answers only after the run.
    grid.held_status_after = 2
    server, down = _server(grid), _server(None, DownStatusHandler)
    url = f"http://127.0.0.1:{server.server_port}"
    leases = {"firefox": "wait_s: 2", "chrome": f"wait_s: 1, api: 'http://127.0.0.1:{down.server_port}'"}
    (tmp_path / "config.yaml").write_text("devices:\n" + "".join(
        f"  {browser}:\n    lease: {{provider: selenium_grid, count: 1, {lease}}}\n    driver_sources:\n"
        f"      - selenium: {{enabled: true, url: '{url}', capabilities: {{browserName: {browser}}}}}\n"
        for browser, lease in leases.items()))
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCase 0,Visit\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nVisit,Launch App\n")
    try:
        run_pool(str(tmp_path), list(leases), use_printer=False)
    finally:
        grid.status_released.set()
        server.shutdown()
        down.shutdown()
    root = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    refused = {(case.get("classname").rpartition(" on ")[2], problem.get("code"))
               for case in root.iter("testcase") for problem in case.iter() if problem.get("code")}
    assert (refused, grid.count) == ({("chrome", "E0102"), ("firefox", "E0107")}, 0)


def test_the_pool_ends_the_grid_session_of_a_device_killed_mid_run(pool):
    """The device tells the pool each session it opens, so when its process is killed in Launch App, the pool ends
    the session it left open, which nothing else would end before the Grid's session timeout."""
    grid = Grid(node(CHROME, max_sessions=1))
    grid.kill_on = "/url"
    passed, _, _ = pool(grid, 1, cases=1)
    assert (passed, grid.count, grid.killed, grid.ended, grid.sessions) == (False, 1, 1, ["s1"], {})


def _free(grid, pending=0, **capabilities):
    """How many browsers ``selenium_grid`` says may start on ``grid`` for an entry with these capabilities."""
    entry = DeviceEntry.model_validate({
        "lease": {"provider": "selenium_grid"},
        "driver_sources": [{"selenium": {"enabled": True, "url": "http://grid.test:4444", "capabilities": capabilities}}],
    })
    provider = provider_for(entry)
    status = grid.status()
    provider.http = lambda method, url, body=None: (200, status)
    return provider.free(0, pending)


@pytest.mark.parametrize(("offered", "asked", "free"), [
    ({"platformName": "WIN11"}, {"platformName": "windows"}, 1),  # a Windows version is of the windows family
    ({"platformName": "LINUX"}, {"platformName": "linux"}, 1),
    ({"platformName": "linux"}, {"platformName": "unix"}, 1),  # linux is of the unix family
    ({"platformName": "mac"}, {"platformName": "sonoma"}, 0),  # a family does not fit one of its versions
    ({"platformName": "linux"}, {"platformName": "windows"}, 0),
    ({"platformName": "linux"}, {"platformName": "any"}, 1),
    ({"platformName": "linux"}, {"platformName": "Amiga"}, 1),  # the Grid reads a name it does not know as none
    ({"browserVersion": "131.0.6778.85"}, {"browserVersion": "131"}, 1),  # parts the request leaves out match any
    ({"browserVersion": "131"}, {"browserVersion": "131.0"}, 1),  # parts the slot leaves out read as 0
    ({"browserVersion": "131.0"}, {"browserVersion": "130"}, 0),
    ({"browserVersion": "131.0"}, {"browserVersion": "stable"}, 1),
    ({"browserVersion": "131"}, {"browserVersion": "\uff11\uff13\uff11"}, 0),  # the Grid reads only ASCII digits as a number
    ({}, {"browserVersion": "131"}, 0),  # a slot that names no version fits only a request that names none
    ({"acceptInsecureCerts": True}, {"acceptInsecureCerts": False}, 0),  # the stereotype's other capabilities count too
    ({"pageLoadStrategy": "EAGER"}, {"pageLoadStrategy": "eager"}, 1),  # text in any case
    ({"se:vncEnabled": True}, {"se:vncEnabled": False}, 1),  # but not the Grid's or a browser's own extensions
    ({"appium:automationName": "UiAutomator2"}, {"appium:automationName": "Espresso"}, 0),  # another extension counts
    ({"custom:options": "a"}, {"custom:options": "b"}, 1),  # unless its name says options
    ({}, {"appium:platformVersion": "14"}, 0),  # a platformVersion the request names must be the slot's
    ({}, {"se:downloadsEnabled": True}, 0),  # managed downloads only on a node that has them
    ({"se:bidiEnabled": False}, {"webSocketUrl": True}, 0),  # BiDi not on a node that turned it off
    ({"se:bidiEnabled": False}, {"capture_responses": True}, 0),  # capture asks the session for BiDi
    ({"browserVersion": "131"}, {"browserVersion": "120", "appium:app": "app.apk"}, 1),  # an app relayed to Appium
], ids=["windows family", "platform case", "unix family", "mac version", "other platform", "any platform",
        "unknown platform", "version prefix", "version zero", "other version", "stable", "fullwidth digits",
        "no version", "other capability", "text capability", "grid extension", "other extension", "options extension",
        "platform version", "managed downloads", "bidi off", "capture asks for bidi", "appium relay"])
def test_a_slot_fits_the_entry_as_the_grids_slot_matcher_says(offered, asked, free):
    assert _free(Grid(node({"browserName": "chrome", **offered})), browserName="chrome", **asked) == free


@pytest.mark.parametrize(("offered", "asked", "free"), [
    ({"acceptInsecureCerts": False}, {}, 0),  # the driver's Firefox options ask for insecure certs when the entry is silent
    ({"acceptInsecureCerts": False}, {"acceptInsecureCerts": False}, 1),  # the entry's own value goes in their place
    ({"acceptInsecureCerts": True}, {}, 1),
], ids=["browser default", "entry's own value", "default the slot takes"])
def test_a_slot_fits_what_the_driver_asks_for_with_its_browsers_defaults(offered, asked, free):
    assert _free(Grid(node({**FIREFOX, **offered})), browserName="firefox", **asked) == free


@pytest.mark.parametrize(("max_sessions", "pending", "free"), [
    (4, 0, 3),  # three idle chrome slots
    (2, 0, 1),  # one session runs, so the node has room for one more
    (1, 0, 0),
    (4, 2, 1),  # two devices of the run were let start and have no session on the Grid yet
    (4, 5, 0),
], ids=["room on the node", "maxSessions caps the idle slots", "node full", "devices starting", "more starting"])
def test_a_node_offers_no_more_sessions_than_its_max_sessions_allows(max_sessions, pending, free):
    grid = Grid(node(CHROME, CHROME, CHROME, CHROME, busy={0}, max_sessions=max_sessions))
    assert _free(grid, pending, browserName="chrome") == free


def test_a_grid_lease_needs_a_selenium_driver():
    entry = DeviceEntry.model_validate({
        "lease": {"provider": "selenium_grid"},
        "driver_sources": [{"appium": {"enabled": True, "url": "http://grid.test:4444", "capabilities": {"platformName": "Android"}}}],
    })
    with pytest.raises(OpticsError) as refused:
        provider_for(entry)
    assert refused.value.code is Code.E0104


def test_lease_api_names_where_the_grid_lists_its_nodes():
    """A Grid whose ``/status`` is not at the hub's url, as behind a proxy that passes only WebDriver commands."""
    entry = DeviceEntry.model_validate({
        "lease": {"provider": "selenium_grid", "api": "http://router.test:4444/"},
        "driver_sources": [{"selenium": {"enabled": True, "url": "http://grid.test/wd/hub", "capabilities": {"browserName": "chrome"}}}],
    })
    provider = provider_for(entry)
    asked = []
    status = Grid(node(CHROME)).status()

    def http(method, url, body=None):
        asked.append((method, url))
        return 200, status

    provider.http = http
    assert (provider.free(0, 0), asked) == (1, [("GET", "http://router.test:4444/status")])
