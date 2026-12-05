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
        # What plan.json answers: 200 with the counts, or an outage's status.
        self.plan_status = 200
        # Fields of plan.json this account answers differently, as a malformed reply.
        self.plan_override: dict = {}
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
        if path == "/api/plan.json" and cloud.plan_status != 200:
            return self._reply(cloud.plan_status, "<html><body>Service Unavailable</body></html>")
        if path == "/api/plan.json":
            with cloud.lock:
                cloud.plan_reads += 1
                running = cloud.running()
            return self._reply(200, {"parallel_sessions_running": running, "parallel_sessions_max_allowed": cloud.limit,
                                     "team_parallel_sessions_max_allowed": cloud.limit, "queued_sessions": 0,
                                     **cloud.plan_override})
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

    def run(cloud, count, device="Samsung Galaxy S2[3-6]$", key="key", wait_s=60, cases=4, split=True, step="Sleep,1"):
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
        (tmp_path / "modules.csv").write_text(f"module_name,module_step,param_1,param_2\nPause,{step}\n")
        passed = run_pool(str(tmp_path), ["galaxy"], split=split, use_printer=False)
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
def test_the_pool_leases_only_what_the_plan_has_free_and_ends_every_session(pool, tmp_path, limit, others, others_for, count):
    cloud = Cloud(limit, others, others_for)
    passed, cases, codes = pool(cloud, count)
    assert (passed, cases, codes) == (True, {(f"Case {n}", "PASS") for n in range(4)}, set())
    assert (cloud.queued, cloud.live) == (0, set())
    assert cloud.most <= limit
    if others == 0 and limit >= 2 and count >= 2:
        assert cloud.most >= 2
    report = (tmp_path / "execution_output" / "report.html").read_text(encoding="utf-8")
    assert "Samsung Galaxy S23 android 13.0, BrowserStack session s1" in report


@pytest.mark.parametrize(("device", "key", "code"), [
    ("Nokia 3310$", "key", "E0108"),          # BrowserStack lists no such device
    ("Samsung Galaxy S2[3-6]$", "wrong", "E0102"),  # the account turns the key down
], ids=["selector matches no device", "credentials refused"])
def test_a_device_the_provider_cannot_serve_is_refused_before_any_session(pool, device, key, code):
    cloud = Cloud(5)
    passed, cases, codes = pool(cloud, 2, device=device, key=key)
    assert (passed, codes, cloud.count) == (False, {code}, 0)


@pytest.mark.parametrize(("plan_status", "override", "code"), [
    (200, {}, "E0107"),  # the plan is full for longer than wait_s
    (503, {}, "E0102"),  # plan.json outage
    (200, {"queued_sessions": "none"}, "E0102"),  # malformed plan counts
], ids=["plan full", "plan.json down", "malformed plan"])
def test_a_device_that_waits_past_wait_s_is_refused_with_why(pool, plan_status, override, code):
    cloud = Cloud(1, others=1)
    cloud.plan_status, cloud.plan_override = plan_status, override
    started = time.monotonic()
    passed, _, codes = pool(cloud, 1, wait_s=1, cases=1)
    assert (passed, codes, cloud.count, time.monotonic() - started < 60) == (False, {code}, 0, True)


def test_a_meeting_is_not_judged_without_a_lease_that_still_waits_to_start(pool):
    """Every device runs every case, so a lease the plan has no room for yet would give the meeting a value later.
    Judging the devices that came, "booked: exactly 1" would pass on one device while two book."""
    cloud = Cloud(1)
    passed, cases, codes = pool(cloud, 2, cases=1, split=False, step="Check Across Devices,booked,booked: exactly 1")
    assert (passed, cases, "E0401" in codes, cloud.most) == (False, {("Case 0", "FAIL")}, True, 1)


def test_a_replicated_meeting_waits_through_normal_start_pacing_when_the_plan_has_room(pool):
    """With ample capacity, devices ramp up 2 s apart; the first device waits at the meeting instead of failing."""
    cloud = Cloud(5)
    passed, cases, codes = pool(cloud, 2, cases=1, split=False, step="Wait For Devices,sync,10")
    assert (passed, cases, codes, cloud.most) == (True, {("Case 0", "PASS")}, set(), 2)


def test_lease_broker_polls_provider_off_main_thread_and_releases_sessions_on_ended(monkeypatch):
    from optics_framework.common.config_handler import config_from
    from optics_framework.helper.lease_broker import Broker
    from optics_framework.helper.leases import Provider

    started = threading.Event()
    release_poll = threading.Event()
    released = []

    class _SlowProvider(Provider):
        name = "slowcloud"
        ramp_s = 0.0

        def free(self, _active: int, _pending: int) -> float:
            started.set()
            release_poll.wait(5)
            return 1.0

        def release(self, session_id: str) -> None:
            released.append(session_id)

    monkeypatch.setattr("optics_framework.helper.lease_broker.provider_for", lambda own: _SlowProvider(own, own.lease))
    cfg = config_from({
        "devices": {
            "galaxy": {
                "driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
                "lease": {"provider": "browserstack", "count": 1, "wait_s": 10},
            }
        }
    })
    broker = Broker(cfg, {"galaxy": "galaxy"}, "run-1")
    assert broker.due() == ([], {})
    assert started.wait(2)
    assert broker.due() == ([], {})
    release_poll.set()
    granted = []
    for _ in range(50):
        granted, _ = broker.due()
        if granted:
            break
        threading.Event().wait(0.02)
    assert [name for name, _ in granted] == ["galaxy"]
    broker.opened("galaxy", "sess-killed-1")
    broker.ended("galaxy")
    broker.finish()
    assert released == ["sess-killed-1"]


def test_lease_broker_poll_resets_after_unexpected_exception_and_retries(monkeypatch):
    from optics_framework.common.config_handler import config_from
    from optics_framework.helper.lease_broker import Broker
    from optics_framework.helper.leases import Provider

    attempts = 0
    first_done = threading.Event()

    class _FlakyProvider(Provider):
        name = "flakycloud"
        ramp_s = 0.0

        def free(self, _active: int, _pending: int) -> float:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_done.set()
                raise RuntimeError("transient socket reset")
            return 1.0

    monkeypatch.setattr("optics_framework.helper.lease_broker.provider_for", lambda own: _FlakyProvider(own, own.lease))
    cfg = config_from({
        "devices": {
            "galaxy": {
                "driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
                "lease": {"provider": "browserstack", "count": 1, "wait_s": 10},
            }
        }
    })
    broker = Broker(cfg, {"galaxy": "galaxy"}, "run-1")
    account = broker.entries["galaxy"].account
    assert broker.due() == ([], {})
    assert first_done.wait(2)
    for _ in range(50):
        if not account.polling:
            break
        threading.Event().wait(0.02)
    assert account.polling is False
    # Consumes the failed poll (backoff + unavailable recorded), then resets next_ask and retries cleanly.
    assert broker.due() == ([], {})
    assert account.unavailable == "transient socket reset"
    account.next_ask = 0.0
    granted = []
    for _ in range(50):
        granted, _ = broker.due()
        if granted:
            break
        threading.Event().wait(0.02)
    assert [name for name, _ in granted] == ["galaxy"]
    assert attempts == 2
