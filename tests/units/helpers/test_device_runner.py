from __future__ import annotations

import asyncio
import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import pytest

from optics_framework.common.Junit_eventhandler import JUnitEventHandler, PlannedCase, get_junit_handler_registry
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EntityType, Event, EventManager, EventStatus
from optics_framework.common.models import ApiData, CaseKind, ElementData, ModuleData, TestCaseNode, TestSuite
from optics_framework.common.runner.event_stream import EventStreamPrinter, OutputMode
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import SplitQueueClient, TestRunner
from optics_framework.helper.execute import populate_module_nodes
from optics_framework.helper.device_runner import (
    DeviceProgress,
    SplitQueueServer,
    merge_junit_reports,
    regular_case_names,
    resolve_target_devices,
    split_test_slices,
)


def _devices_cfg(top_driver: bool = False) -> Config:
    return Config(
        driver_sources=[{"playwright": {"enabled": True}}] if top_driver else [],
        devices={
            "chrome_a": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]},
            "chrome_b": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]},
            "chrome_c": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]},
        },
    )


def test_resolve_target_devices_modes_and_errors():
    cfg = _devices_cfg(top_driver=False)

    with pytest.raises(OpticsError, match="--device"):
        resolve_target_devices(cfg)

    with pytest.raises(OpticsError, match="only one"):
        resolve_target_devices(cfg, device="chrome_a", each_device=[])

    with pytest.raises(OpticsError, match="--jobs"):
        resolve_target_devices(cfg, each_device=[], jobs=0)

    with pytest.raises(OpticsError, match="Duplicate"):
        resolve_target_devices(cfg, each_device=["chrome_a", "chrome_a"])

    with pytest.raises(OpticsError, match="did you mean 'chrome_c'"):
        resolve_target_devices(cfg, each_device=["chrome_z"])

    assert resolve_target_devices(_devices_cfg(top_driver=True)) is None
    assert resolve_target_devices(cfg, device="chrome_b") is None

    all_plan = resolve_target_devices(cfg, each_device=[], jobs=2)
    assert all_plan is not None
    assert all_plan.targets == ["chrome_a", "chrome_b", "chrome_c"]
    assert all_plan.split is False
    assert all_plan.jobs == 2

    split_plan = resolve_target_devices(cfg, split=["chrome_c", "chrome_a"])
    assert split_plan is not None
    assert split_plan.targets == ["chrome_c", "chrome_a"]
    assert split_plan.split is True
    assert split_plan.jobs == 2


def test_split_test_slices_round_robin_and_caps_idle_devices():
    slices = split_test_slices(["T1", "T2", "T3"], ["d1", "d2"])
    assert slices == [("d1", ["T1", "T3"]), ("d2", ["T2"])]

    short = split_test_slices(["T1"], ["d1", "d2", "d3"])
    assert short == [("d1", ["T1"])]


def test_split_queue_server_concurrent_claims_and_auth():
    tests = [f"Case_{idx}" for idx in range(25)]
    with SplitQueueServer(tests) as srv:
        bad_req = urllib.request.Request(
            f"{srv.url}/claim",
            data=b'{"device": "rogue"}',
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=2.0)
        assert exc_info.value.code == 401

        def worker(dev_id: str) -> list[str]:
            client = SplitQueueClient(srv.url, srv.token, dev_id)
            got: list[str] = []
            while True:
                item = client.claim()
                if item is None:
                    return got
                got.append(item)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker, f"dev_{n}") for n in range(4)]
            per_worker = [f.result() for f in futs]

        claimed = [name for items in per_worker for name in items]
        assert sorted(claimed) == sorted(tests)
        assert len(claimed) == len(tests)
        assert srv.unclaimed() == []


def test_split_queue_server_reports_unclaimed_cases():
    with SplitQueueServer(["A", "B", "C"]) as srv:
        client = SplitQueueClient(srv.url, srv.token, "d1")
        assert client.claim() == "A"
        assert srv.unclaimed() == ["B", "C"]


@pytest.mark.parametrize(
    ("url", "token_file"),
    [("http://127.0.0.1:1", "missing"), ("ftp://127.0.0.1:1", "present"), ("", "present")],
)
def test_a_split_queue_that_cannot_be_used_stops_the_worker(monkeypatch, tmp_path, url, token_file):
    key = tmp_path / "token"
    key.write_text("secret", encoding="utf-8")
    monkeypatch.setenv("OPTICS_SPLIT_URL", url)
    monkeypatch.setenv("OPTICS_SPLIT_TOKEN_FILE", str(key if token_file == "present" else tmp_path / "gone"))

    with pytest.raises(OpticsError) as exc_info:
        SplitQueueClient.from_env("d1")

    assert exc_info.value.code is Code.E0501


def test_a_claim_reply_cut_short_is_retried_with_the_same_claim():
    with SplitQueueServer(["A", "B"]) as srv:
        calls = []
        real_urlopen = urllib.request.urlopen

        def cut_once(req, timeout):
            calls.append(req)
            resp = real_urlopen(req, timeout=timeout)
            if len(calls) == 1:
                resp.close()
                raise http.client.IncompleteRead(b"")
            return resp

        client = SplitQueueClient(srv.url, srv.token, "d1")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(urllib.request, "urlopen", cut_once)
            assert client.claim() == "A"
        assert srv.unclaimed() == ["B"]


def test_event_stream_plain_prefixes_device_when_present():
    printer = EventStreamPrinter(OutputMode.PLAIN)
    dev_event = Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc-1",
        name="Login",
        status=EventStatus.PASS,
        extra={"device": "pixel_7"},
        elapsed=1.25,
    )
    plain_event = Event(
        entity_type=EntityType.TEST_CASE,
        entity_id="tc-1",
        name="Login",
        status=EventStatus.PASS,
        extra={},
        elapsed=1.25,
    )
    assert '[pixel_7] PASS     test case "Login" (1.2s)' in printer.format_plain(dev_event)
    assert '[pixel_7]' not in printer.format_plain(plain_event)


def test_junit_handler_device_attribute_and_append_plan(tmp_path):
    xml_path = tmp_path / "junit.xml"
    handler = JUnitEventHandler(xml_path, suite_name="shop", device="pixel_7")
    handler.plan_run("s1", [PlannedCase("Suite Setup", "suite_setup", []), PlannedCase("Suite Teardown", "suite_teardown", [])])
    handler.append_plan("s1", [PlannedCase("Checkout", "test", [("Pay", ["Press Element"])])])
    assert [c.name for c in handler.run_plans["s1"]] == ["Suite Setup", "Checkout", "Suite Teardown"]
    handler.close()

    root = ET.parse(xml_path).getroot()
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.get("name") == "shop [pixel_7]"
    assert suite.get("device") == "pixel_7"
    cases = suite.findall("testcase")
    assert [c.get("name") for c in cases] == ["Suite Setup", "Checkout", "Suite Teardown"]
    assert all(c.get("classname") == "shop [pixel_7]" for c in cases)


def test_merge_junit_reports_handles_pass_crash_and_unclaimed(tmp_path):
    dev_a_dir = tmp_path / "dev_a"
    dev_a_dir.mkdir()
    dev_a_dir.joinpath("junit_output.xml").write_text(
        '<testsuites><testsuite name="shop [dev_a]" device="dev_a" tests="1" failures="0" errors="0" skipped="0" time="1.0">'
        '<testcase name="Login" classname="shop [dev_a]" time="1.0" status="PASS" /></testsuite></testsuites>',
        encoding="utf-8",
    )

    states = [
        DeviceProgress(device="dev_a", status="PASS", passed=1, exit_code=0, elapsed=1.0),
        DeviceProgress(
            device="dev_b",
            status="ERROR",
            exit_code=1,
            elapsed=0.4,
            stderr_lines=["Cannot start: E0102", "Appium crashed"],
        ),
    ]
    dest, has_failures = merge_junit_reports(tmp_path, "shop", states, ["Cart"])
    assert has_failures is True
    root = ET.parse(dest).getroot()
    suites = root.findall("testsuite")
    assert [s.get("device") for s in suites] == ["dev_a", "dev_b", "unclaimed"]
    assert suites[1].get("errors") == "1"
    assert "Appium crashed" in (suites[1].find("testcase/error").text or "")
    assert suites[2].find("testcase").get("name") == "Cart"
    assert suites[2].find("testcase/error").get("code") == Code.E0701.value


def _build_split_suite() -> tuple[TestCaseNode, ModuleData]:
    suite = TestSuite()
    suite_setup = TestCaseNode(name="Suite Setup", kind=CaseKind.SUITE_SETUP)
    test_one = TestCaseNode(name="T1", kind=CaseKind.TEST)
    test_two = TestCaseNode(name="T2", kind=CaseKind.TEST)
    test_three = TestCaseNode(name="T3", kind=CaseKind.TEST)
    suite_teardown = TestCaseNode(name="Suite Teardown", kind=CaseKind.SUITE_TEARDOWN)
    modules = ModuleData(
        modules={
            "ModInit": [("step_ok", ["suite"])],
            "ModOne": [("step_reg", ["one"])],
            "ModTwo": [("step_reg", ["two"])],
            "ModThree": [("step_reg", ["three"])],
            "ModEnd": [("step_ok", ["teardown"])],
        }
    )
    for tc, mod_name in (
        (suite_setup, "ModInit"),
        (test_one, "ModOne"),
        (test_two, "ModTwo"),
        (test_three, "ModThree"),
        (suite_teardown, "ModEnd"),
    ):
        populate_module_nodes(tc, [mod_name], modules)
        suite.add_test_case(tc)
    assert regular_case_names(suite.test_cases_head) == ["T1", "T2", "T3"]
    return suite.test_cases_head, modules


@pytest.mark.asyncio
async def test_test_runner_dynamic_split_stops_dead_worker_so_healthy_finishes(monkeypatch, tmp_path):
    executed: dict[str, list[str]] = {"dev_a": [], "dev_b": []}

    class FakeSession:
        def __init__(self, sid: str, dev: str, head: TestCaseNode, modules: ModuleData, out_dir: str) -> None:
            self.session_id = sid
            self.device = dev
            self.test_cases = head
            self.modules = modules
            self.elements = ElementData()
            self.apis = ApiData()
            self.config = Config(name="split_demo", execution_output_path=out_dir)
            self.config_handler = SimpleNamespace(config=self.config)
            self.driver = None
            self.error_definitions = None
            self.optics = SimpleNamespace(
                get_element_source=lambda: None,
                get_text_detection=lambda: None,
                get_image_detection=lambda: None,
            )

    a_in_regular_test = threading.Event()

    def make_keywords(dev: str) -> dict:
        def step_ok(label: str) -> None:
            executed[dev].append(label)

        def step_reg(label: str) -> None:
            executed[dev].append(label)
            if dev == "dev_a":
                a_in_regular_test.set()
                raise OpticsError(Code.E0106, message="session died")

        return {"step_ok": step_ok, "step_reg": step_reg}

    head_a, mods = _build_split_suite()
    head_b, _ = _build_split_suite()

    with SplitQueueServer(["T1", "T2", "T3"]) as srv:
        monkeypatch.setenv("OPTICS_SPLIT_URL", srv.url)
        monkeypatch.setenv("OPTICS_SPLIT_TOKEN_FILE", str(srv.token_file))

        async def run_one(dev: str, head: TestCaseNode) -> TestRunner:
            out_dir = str(tmp_path / dev)
            sess = FakeSession(f"sid-{dev}", dev, head, mods, out_dir)
            em = EventManager(device=dev)
            em.start()
            get_junit_handler_registry().setup_junit_for_session(sess.session_id, sess.config, device=dev)
            runner = TestRunner(sess, make_keywords(dev), NullResultPrinter(), em)
            try:
                if dev == "dev_b":
                    assert await asyncio.to_thread(a_in_regular_test.wait, 30)
                await runner.run_all()
            finally:
                while not em.event_queue.empty():
                    await asyncio.sleep(0)
                await asyncio.sleep(0)
                em.stop()
                get_junit_handler_registry().cleanup_session(sess.session_id)
            return runner

        r_a, r_b = await asyncio.gather(run_one("dev_a", head_a), run_one("dev_b", head_b))

        assert srv.unclaimed() == []
        reg_a = [x for x in executed["dev_a"] if x in {"one", "two", "three"}]
        reg_b = [x for x in executed["dev_b"] if x in {"one", "two", "three"}]
        # dev_a raises E0106 on its first claimed regular test so it stops claiming; dev_b completes the rest.
        assert len(reg_a) == 1
        assert len(reg_b) == 2
        assert sorted([*reg_a, *reg_b]) == ["one", "three", "two"]
        assert all(tc.status == "PASS" for tc in r_b.result_printer.test_state.values())
        assert set(r_a.result_printer.test_state) == {"Suite Setup", f"T{1 + ['one', 'two', 'three'].index(reg_a[0])}", "Suite Teardown"}
