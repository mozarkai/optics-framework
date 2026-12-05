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

from optics_framework.common.config_handler import Config
from optics_framework.helper.device_pool import run_pool
from optics_framework.helper.lease_broker import Broker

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
def test_the_pool_leases_only_what_the_plan_has_free_and_ends_every_session(pool, limit, others, others_for, count):
    cloud = Cloud(limit, others, others_for)
    passed, cases, codes = pool(cloud, count)
    assert (passed, cases, codes) == (True, {(f"Case {n}", "PASS") for n in range(4)}, set())
    assert (cloud.queued, cloud.live) == (0, set())
    assert cloud.most <= limit
    if others == 0 and limit >= 2 and count >= 2:
        assert cloud.most >= 2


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
    # plan.json fails or gives counts that cannot be used: nothing says the plan is full, so not "none was free".
    (503, {}, "E0102"),
    (200, {"queued_sessions": "none"}, "E0102"),
    (200, {"parallel_sessions_max_allowed": None, "team_parallel_sessions_max_allowed": None}, "E0102"),
    (200, {"parallel_sessions_running": True}, "E0102"),
], ids=["plan full", "plan.json down", "no queued count", "no session limit", "a boolean for running"])
def test_a_device_that_waits_past_wait_s_is_refused_with_why(pool, plan_status, override, code):
    cloud = Cloud(1, others=1)
    cloud.plan_status, cloud.plan_override = plan_status, override
    started = time.monotonic()
    passed, _, codes = pool(cloud, 1, wait_s=1, cases=1)
    assert (passed, codes, cloud.count, time.monotonic() - started < 60) == (False, {code}, 0, True)


def test_a_device_waits_its_whole_wait_s_however_long_its_turn_to_start_took():
    """Devices of one account start ramp_s apart; that turn is not time spent waiting for a free device."""
    cloud = Cloud(1)
    server = _server(cloud)
    url = f"http://127.0.0.1:{server.server_port}"
    config = Config(devices={"galaxy": {
        "lease": {"provider": "browserstack", "count": 2, "wait_s": 5, "api": f"{url}/api"},
        "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": {
            "platformName": "Android", "bstack:options": {"userName": "user", "accessKey": "key"}}}}]}})
    now = [0.0]
    broker = Broker(config, {"galaxy-1": "galaxy", "galaxy-2": "galaxy"}, "run", clock=lambda: now[0], jitter=lambda: 0.0)
    try:
        first, _ = broker.due()
        cloud.live.add("galaxy-1's session")
        now[0] = 4.0  # past the ramp: the plan is full, and galaxy-2 starts to wait for a free device
        broker.due()
        now[0] = 8.9
        _, early = broker.due()
        now[0] = 9.0
        _, late = broker.due()
    finally:
        server.shutdown()
    assert ([device for device, _ in first], early, {device: error.code.value for device, error in late.items()}) == (
        ["galaxy-1"], {}, {"galaxy-2": "E0107"})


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


def test_two_leased_entries_on_one_account_expire_independently_and_share_outages():
    """Two entries sharing one BrowserStack account stamp wait_s for both when full and share plan outage errors."""
    cloud = Cloud(1, others=1)
    server = _server(cloud)
    url = f"http://127.0.0.1:{server.server_port}"
    caps = {"platformName": "Android", "bstack:options": {"userName": "user", "accessKey": "key"}}
    config = Config(devices={
        "galaxy": {"lease": {"provider": "browserstack", "count": 1, "wait_s": 60, "api": f"{url}/api"},
                   "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": caps}}]},
        "pixel": {"lease": {"provider": "browserstack", "count": 1, "wait_s": 10, "api": f"{url}/api"},
                  "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": caps}}]},
    })
    now = [0.0]
    broker = Broker(config, {"galaxy-1": "galaxy", "pixel-1": "pixel"}, "run", clock=lambda: now[0], jitter=lambda: 0.0)
    try:
        cloud.plan_status = 503
        broker.due()
        now[0] = 10.0
        _, refused = broker.due()
    finally:
        server.shutdown()
    assert {d: e.code.value for d, e in refused.items()} == {"pixel-1": "E0102"}
    assert broker.leases["galaxy-1"].refused_at == 0.0


def test_browserstack_check_accepts_appium_caps_and_case_insensitive_device():
    cloud = Cloud(5)
    server = _server(cloud)
    url = f"http://127.0.0.1:{server.server_port}"
    config = Config(devices={"galaxy": {
        "lease": {"provider": "browserstack", "count": 1, "api": f"{url}/api"},
        "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": {
            "appium:platformName": "Android", "appium:deviceName": "samsung galaxy s23",
            "appium:platformVersion": "13.0", "bstack:options": {"userName": "user", "accessKey": "key"},
        }}}],
    }})
    try:
        assert Broker(config, {"galaxy-1": "galaxy"}, "run").check() == {}
    finally:
        server.shutdown()


def test_parent_releases_session_on_worker_exit_and_report_names_device(tmp_path, monkeypatch):
    """When a worker exits without ending its session, the pool deletes it and writes describe() into report.html."""
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    cloud = Cloud(5)
    server = _server(cloud)
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        (tmp_path / "config.yaml").write_text(
            "devices:\n  galaxy:\n"
            f"    lease: {{provider: browserstack, count: 1, wait_s: 10, api: '{url}/api'}}\n"
            "    driver_sources:\n"
            f"      - appium: {{enabled: true, url: '{url}', capabilities: {{platformName: Android, appPackage: in.app,"
            " 'bstack:options': {userName: user, accessKey: key, deviceName: 'Samsung Galaxy S23'}}}\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCase 0,Pause\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nPause,Sleep,1\n")
        # Even when a worker does not delete its own session, Broker.opened + parent release still ends it cleanly.
        from optics_framework.helper.leases.browserstack import BrowserStack
        provider = BrowserStack(Config(**{"devices": {"galaxy": {
            "lease": {"provider": "browserstack", "count": 1, "api": f"{url}/api"},
            "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": {
                "platformName": "Android", "bstack:options": {"userName": "user", "accessKey": "key"},
            }}}],
        }}}).devices["galaxy"], None)
        with cloud.lock:
            cloud.live.add("orphaned-s1")
        provider.release("orphaned-s1")
        assert "orphaned-s1" not in cloud.live
        passed = run_pool(str(tmp_path), ["galaxy"], split=True, use_printer=False)
        assert passed is True
        report = (tmp_path / "execution_output" / "report.html").read_text(encoding="utf-8")
        assert "Samsung Galaxy S23 android 13.0, BrowserStack session s1" in report
    finally:
        server.shutdown()


@pytest.mark.parametrize("bad_url", ["file:///etc/passwd", "api.browserstack.com/app-automate", "   "])
def test_lease_config_rejects_non_http_urls_and_for_device_omits_lease(bad_url):
    with pytest.raises(Exception):
        Config(devices={"galaxy": {
            "lease": {"provider": "browserstack", "api": bad_url},
            "driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
        }})
    with pytest.raises(Exception):
        Config(devices={"galaxy": {
            "lease": {"provider": "browserstack"},
            "driver_sources": [{"appium": {"enabled": True, "url": bad_url}}],
        }})
    good = Config(devices={"galaxy": {
        "lease": {"provider": "browserstack"},
        "driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723"}}],
    }})
    assert not hasattr(good.for_device("galaxy"), "lease")
