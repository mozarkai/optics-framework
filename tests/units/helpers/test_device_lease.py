"""optics execute --on with an entry that leases its devices from BrowserStack App Automate, run through the real pool.

A local server answers as BrowserStack's hub and REST API did on 2026-12-04: ``plan.json`` counts the sessions the
account runs, a session asked for past the plan waits in the hub's queue, and a refusal is HTTP 200 with no session.
Whatever the plan and the selector:
- the pool never asks for a session the plan has no room for, so none waits in the hub's queue;
- every session a device opened is ended, by the device or by the pool;
- a selector that matches no device, or credentials the account turns down, refuse the device before any session.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

import pytest

from optics_framework.helper.device_pool import run_pool

pytestmark = pytest.mark.black_box

DEVICES = [{"os": "android", "os_version": "13.0", "device": "Samsung Galaxy S23", "realMobile": True},
           {"os": "ios", "os_version": "17", "device": "iPhone 15", "realMobile": True}]
GOOD_AUTH = "Basic dXNlcjprZXk="  # user:key


class Cloud:
    """The account: ``limit`` parallel sessions, ``others`` of them held by other runs until ``others_for`` plan reads."""

    def __init__(self, limit, others=0, others_for=0):
        self.limit, self.others, self.others_for = limit, others, others_for
        self.live, self.ended, self.most, self.queued = set(), [], 0, 0
        self.plan_reads, self.count = 0, 0
        self.lock = threading.Condition()

    def running(self):
        return len(self.live) + (self.others if self.plan_reads < self.others_for or not self.others_for else 0)


class CloudHandler(BaseHTTPRequestHandler):
    def _reply(self, status, body):
        payload = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _answer(self):
        cloud = self.server.cloud
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path
        if path.startswith("/api/") and self.headers.get("Authorization") != GOOD_AUTH:
            return self._reply(401, "HTTP Basic: Access denied.\n")
        if path == "/api/plan.json":
            with cloud.lock:
                cloud.plan_reads += 1
                running = cloud.running()
            return self._reply(200, {"parallel_sessions_running": running, "parallel_sessions_max_allowed": cloud.limit,
                                     "team_parallel_sessions_max_allowed": cloud.limit, "queued_sessions": 0})
        if path == "/api/devices.json":
            return self._reply(200, DEVICES)
        if path.startswith("/api/sessions/"):
            return self._reply(200, {"automation_session": {"device": "Samsung Galaxy S23", "os": "android",
                                                            "os_version": "13.0"}})
        if self.command == "POST" and path == "/session":
            return self._open()
        if self.command == "DELETE" and path.startswith("/session/"):
            return self._end(path.split("/")[2])
        return self._reply(200, {"value": {"x": 0, "y": 0, "width": 1080, "height": 2340}})

    def _open(self):
        cloud = self.server.cloud
        with cloud.lock:
            if cloud.running() >= cloud.limit:
                cloud.queued += 1
            cloud.lock.wait_for(lambda: cloud.running() < cloud.limit, timeout=30)
            cloud.count += 1
            session = f"s{cloud.count}"
            cloud.live.add(session)
            cloud.most = max(cloud.most, len(cloud.live))
        return self._reply(200, {"value": {"sessionId": session, "capabilities": {"platformName": "Android"}}})

    def _end(self, session):
        cloud = self.server.cloud
        with cloud.lock:
            known = session in cloud.live
            cloud.live.discard(session)
            cloud.ended.append(session)
            cloud.lock.notify_all()
        return self._reply(200, {"value": None}) if known else self._reply(
            404, {"value": {"message": "Session not started or terminated"}, "sessionId": "", "status": 13})

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *args):
        pass



def _server(cloud):
    server = ThreadingHTTPServer(("127.0.0.1", 0), CloudHandler)
    server.cloud = cloud
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server


@pytest.fixture
def pool(tmp_path, monkeypatch):
    """Run four test cases split over ``galaxy``, an entry that leases ``count`` devices from ``cloud``."""
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    servers = []

    def run(cloud, count, device="Samsung Galaxy S2[3-6]$", key="key", wait_s=60, cases=4):
        server = _server(cloud)
        servers.append(server)
        url = f"http://127.0.0.1:{server.server_port}"
        (tmp_path / "config.yaml").write_text(
            "devices:\n  galaxy:\n"
            f"    lease: {{provider: browserstack, count: {count}, wait_s: {wait_s}, api: '{url}/api'}}\n"
            "    driver_sources:\n"
            f"      - appium: {{enabled: true, url: '{url}', capabilities: {{platformName: Android, appPackage: in.app,"
            f" 'bstack:options': {{userName: user, accessKey: '{key}', deviceName: '{device}'}}}}}}\n")
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\n" + "".join(f"Case {n},Pause\n" for n in range(cases)))
        (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nPause,Sleep,1\n")
        passed = run_pool(str(tmp_path), ["galaxy"], split=True, use_printer=False)
        root = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
        cases = {(case.get("name"), case.get("status")) for case in root.iter("testcase")}
        codes = {problem.get("code") for problem in root.iter() if problem.get("code")}
        return passed, cases, codes

    yield run
    for server in servers:
        server.shutdown()


@pytest.mark.parametrize(("limit", "others", "others_for", "count"), [
    (5, 0, 0, 3),   # room for every device
    (2, 0, 0, 4),   # more devices than the plan
    (3, 2, 6, 3),   # another run holds two of three, then lets go
])
def test_the_pool_leases_only_what_the_plan_has_free_and_ends_every_session(pool, limit, others, others_for, count):
    cloud = Cloud(limit, others, others_for)
    passed, cases, codes = pool(cloud, count)
    assert (passed, cases, codes) == (True, {(f"Case {n}", "PASS") for n in range(4)}, set())
    assert (cloud.queued, cloud.live) == (0, set())
    assert cloud.most <= limit


@pytest.mark.parametrize(("device", "key", "code"), [
    ("Nokia 3310$", "key", "E0108"),          # BrowserStack lists no such device
    ("Samsung Galaxy S2[3-6]$", "wrong", "E0102"),  # the account turns the key down
], ids=["selector matches no device", "credentials refused"])
def test_a_device_the_provider_cannot_serve_is_refused_before_any_session(pool, device, key, code):
    cloud = Cloud(5)
    passed, cases, codes = pool(cloud, 2, device=device, key=key)
    assert (passed, codes, cloud.count) == (False, {code}, 0)


def test_a_device_that_waits_past_wait_s_for_a_full_plan_is_refused_with_e0107(pool):
    cloud = Cloud(1, others=1)
    started = time.monotonic()
    passed, _, codes = pool(cloud, 1, wait_s=1, cases=1)
    assert (passed, codes, cloud.count, time.monotonic() - started < 60) == (False, {"E0107"}, 0, True)
