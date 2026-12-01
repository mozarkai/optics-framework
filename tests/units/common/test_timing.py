"""Behavioral tests for run timing reports, template caching, and round-frame reuse."""

from __future__ import annotations

import json
import os

import cv2
import numpy as np

from optics_framework.common.models import TemplateData
from optics_framework.common.strategies import StrategyManager
from optics_framework.common.timing import RunTimer, bind_run_timer, timed_phase
from optics_framework.engines.vision_models.base_methods import load_template
from optics_framework.helper.execute import run_project
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource


def test_run_timer_keeps_nested_phases_exclusive_and_writes_report(
    tmp_path, monkeypatch
):
    from optics_framework.common import timing as timing_mod

    clock = {"now": 100.0}
    monkeypatch.setattr(timing_mod.time, "perf_counter", lambda: clock["now"])

    timer = RunTimer()
    timer.set_wall_start(99.75)
    timer.record_phase("setup", 0.25)
    with bind_run_timer(timer):
        snap = timer.snapshot_phases()
        with timed_phase("locate"):
            clock["now"] += 0.02
            with timed_phase("capture"):
                clock["now"] += 0.05
                timing_mod.record_phase("wait", 0.05)
                clock["now"] += 0.02
            clock["now"] += 0.08
            timer.record_strategy("XPathStrategy", True, 0.04)
        timer.record_step("Press Element", "PASS", 0.17, snap)

    clock["now"] = 100.25
    report_path = timer.write_report(tmp_path)
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["total_wall_s"] == 0.5
    assert data["tracked_s"] == 0.42
    assert data["tracked_s"] <= data["total_wall_s"]
    assert data["phases"]["setup"]["total_s"] == 0.25
    assert data["phases"]["wait"]["total_s"] == 0.05
    assert data["phases"]["capture"]["total_s"] == 0.02
    assert data["phases"]["locate"]["total_s"] == 0.1
    assert data["strategies"]["XPathStrategy"] == {
        "attempts": 1,
        "hits": 1,
        "misses": 0,
        "total_s": 0.04,
    }
    assert data["slowest_steps"][0]["name"] == "Press Element"
    assert any(line.startswith("Timing phases:") for line in timer.summary_lines())


def test_load_template_isolates_mutations_and_refreshes_on_file_change(tmp_path):
    img_path = tmp_path / "btn.png"
    first = np.full((12, 16, 3), 50, dtype=np.uint8)
    cv2.imwrite(str(img_path), first)
    templates = TemplateData(templates={"btn.png": str(img_path)})

    loaded_a = load_template("btn.png", templates)
    loaded_a[:] = 0
    loaded_b = load_template("btn.png", templates)
    assert int(loaded_b[0, 0, 0]) == 50

    updated = np.full((12, 16, 3), 200, dtype=np.uint8)
    cv2.imwrite(str(img_path), updated)
    stat = img_path.stat()
    os.utime(img_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    loaded_c = load_template("btn.png", templates)
    assert int(loaded_c[0, 0, 0]) == 200


def test_load_template_resolves_symlink_parent(tmp_path):
    import pytest

    assets = tmp_path / "assets"
    nested = assets / "nested"
    nested.mkdir(parents=True)
    target = assets / "btn.png"
    cv2.imwrite(str(target), np.full((8, 8, 3), 123, dtype=np.uint8))

    link = tmp_path / "link"
    try:
        link.symlink_to(nested, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    via_link = str(link / ".." / "btn.png")
    templates = TemplateData(templates={"btn.png": via_link})
    loaded = load_template("btn.png", templates)
    assert int(loaded[0, 0, 0]) == 123


def test_load_template_cache_bounds_total_bytes_and_skips_oversized_entries(
    tmp_path, monkeypatch
):
    from optics_framework.engines.vision_models import base_methods

    cache = base_methods._BoundedTemplateCache(
        max_entries=128, max_bytes=600, max_entry_bytes=900
    )
    monkeypatch.setattr(base_methods, "_template_cache", cache)

    paths = {}
    for name in ("a.png", "b.png", "c.png"):
        path = tmp_path / name
        cv2.imwrite(str(path), np.full((10, 10, 3), 10, dtype=np.uint8))
        paths[name] = str(path)
    big_path = tmp_path / "big.png"
    cv2.imwrite(str(big_path), np.full((20, 20, 3), 20, dtype=np.uint8))
    paths["big.png"] = str(big_path)
    templates = TemplateData(templates=paths)

    assert load_template("a.png", templates).nbytes == 300
    assert cache.total_bytes == 300
    assert load_template("b.png", templates).nbytes == 300
    assert cache.total_bytes == 600
    assert load_template("c.png", templates).nbytes == 300
    assert cache.total_bytes == 600

    oversized = load_template("big.png", templates)
    assert oversized.shape == (20, 20, 3)
    assert cache.total_bytes == 600


def test_assert_reuses_round_frame_instead_of_capturing_twice(fake_time):
    class CountingSource(PhoneSource):
        def __init__(self, phone, driver):
            super().__init__(phone, driver)
            self.captures = 0

        def capture(self):
            self.captures += 1
            return super().capture()

    phone = Phone([Node("Submit", (50, 50))])
    source = CountingSource(phone, PhoneDriver(phone))
    manager = StrategyManager(
        source, text_detection=None, image_detection=None, annotate_assertions=True
    )

    passed, _, annotated = manager.assert_presence(
        ["Submit"], "Text", timeout=1, rule="any"
    )
    assert passed is True
    assert annotated is not None
    assert source.captures == 1


def test_batch_run_writes_time_report_and_logs_strategy_durations(
    tmp_path, monkeypatch
):
    from optics_framework.api.action_keyword import ActionKeyword
    from optics_framework.api.verifier import Verifier
    from optics_framework.common.optics_builder import OpticsBuilder

    class FakeAction:
        _pop_last_heal_info = ActionKeyword._pop_last_heal_info
        _assert_step = None

        def __init__(self, builder):
            self._last_heal_info = None
            self.strategy_manager = StrategyManager(
                PhoneSource(
                    Phone([Node("Login", (40, 40))]),
                    PhoneDriver(Phone([Node("Login", (40, 40))])),
                ),
                text_detection=None,
                image_detection=None,
            )

        def press_element(self, element, *args, **kwargs):
            list(self.strategy_manager.locate(element))

    class FakeVerifier:
        pass

    def fake_build(self, cls):
        if cls is ActionKeyword:
            return FakeAction(self)
        if cls is Verifier:
            return FakeVerifier()
        return FakeVerifier()

    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(OpticsBuilder, "build", fake_build)
    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - appium:\n      enabled: true\n      url: 'http://127.0.0.1:9/wd/hub'\n"
        "      capabilities: {platformName: Android}\n"
        "elements_sources:\n  - appium_find_element: {enabled: true}\n"
        "file_log: true\nlog_level: INFO\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\nLoginFlow,DoLogin\n", encoding="utf-8"
    )
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1\nDoLogin,Press Element,Login\n",
        encoding="utf-8",
    )
    (tmp_path / "elements.csv").write_text(
        "Element_Name,Element_ID\n", encoding="utf-8"
    )

    assert run_project(str(tmp_path), use_printer=False) is True
    report = json.loads(
        (tmp_path / "execution_output" / "time_report.json").read_text(encoding="utf-8")
    )
    assert report["tracked_s"] <= report["total_wall_s"]
    assert "setup" in report["phases"]
    assert "locate" in report["phases"]
    assert "report_flush" in report["phases"]
    assert report["strategies"]["TextElementStrategy"]["hits"] == 1
    assert report["slowest_steps"][0]["name"] == "Press Element"
    exec_log = (tmp_path / "execution_output" / "execution_logs.log").read_text(
        encoding="utf-8"
    )
    assert "duration:" in exec_log
    assert "Timing phases:" in exec_log


def _drain_events(event_manager) -> list:
    events = []
    while not event_manager.event_queue.empty():
        events.append(event_manager.event_queue.get_nowait())
    return events


def test_is_method_implemented_caches_class_checks_and_respects_instance_overrides():
    from optics_framework.common.strategies import (
        LocatorStrategy,
        _is_class_method_implemented,
    )

    class RealSource:
        def locate(self):
            return "ok"

    class StubSource:
        def locate(self):
            raise NotImplementedError

    class SingleLineDocStub:
        def locate(self):
            """Single-line docstring."""
            raise NotImplementedError

    class OneLinerStub:
        def locate(self):
            raise NotImplementedError  # noqa: E704

    _is_class_method_implemented.cache_clear()
    before = _is_class_method_implemented.cache_info()
    assert LocatorStrategy._is_method_implemented(RealSource(), "locate") is True
    assert LocatorStrategy._is_method_implemented(RealSource(), "locate") is True
    after = _is_class_method_implemented.cache_info()
    assert after.hits == before.hits + 1
    assert LocatorStrategy._is_method_implemented(StubSource(), "locate") is False
    assert (
        LocatorStrategy._is_method_implemented(SingleLineDocStub(), "locate") is False
    )
    assert LocatorStrategy._is_method_implemented(OneLinerStub(), "locate") is False

    overridden = StubSource()
    overridden.locate = lambda: "custom"
    assert LocatorStrategy._is_method_implemented(overridden, "locate") is True


def test_keyword_executor_populates_timing_fields_on_pass_and_fail():
    import asyncio
    from optics_framework.common.error import OpticsError
    from optics_framework.common.events import EventManager, EventStatus
    from optics_framework.common.execution import KeywordExecutor

    class FakeSession:
        session_id = "kw-exec-1"

        def __init__(self):
            self.keyword_lock = asyncio.Lock()

    class FakeRunner:
        def __init__(self):
            self.keyword_map = {
                "greet": lambda: "hi",
                "explode": lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            }

    async def exercise():
        manager = EventManager()
        runner = FakeRunner()
        session = FakeSession()
        await KeywordExecutor("greet", [], manager).execute(session, runner)
        try:
            await KeywordExecutor("explode", [], manager).execute(session, runner)
            raise AssertionError("expected OpticsError")
        except OpticsError:
            pass
        return _drain_events(manager)

    events = asyncio.run(exercise())
    assert [ev.status for ev in events] == [EventStatus.PASS, EventStatus.FAIL]
    for ev in events:
        assert ev.start_time is not None
        assert ev.end_time is not None
        assert ev.end_time >= ev.start_time
        assert ev.elapsed is not None
        assert ev.elapsed >= 0


def test_pytest_runner_populates_timing_fields_on_pass_and_fail():
    from types import SimpleNamespace
    import pytest
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.events import (
        EventManager,
        EventStatus,
        EventSubscriber,
    )
    from optics_framework.common.models import ElementData
    from optics_framework.common.runner.test_runnner import PytestRunner
    from optics_framework.common.timing import get_run_timer, remove_run_timer

    class Collector(EventSubscriber):
        def __init__(self):
            self.events = []

        async def on_event(self, event):
            self.events.append(event)

    config = Config()
    session = SimpleNamespace(
        session_id="pt-1",
        test_cases=None,
        modules={},
        elements=ElementData(),
        apis=None,
        config=config,
        config_handler=ConfigHandler(config),
    )
    manager = EventManager()
    collector = Collector()
    manager.subscribe("collector", collector)
    runner = PytestRunner(session, {"greet": lambda: "ok"}, manager)

    assert runner._execute_keyword("Greet", []) is True
    with pytest.raises(pytest.fail.Exception):
        runner._execute_keyword("Unknown Kw", [])

    events = [ev for ev in collector.events if ev.status != EventStatus.RUNNING]
    assert [ev.status for ev in events] == [EventStatus.PASS, EventStatus.FAIL]
    for ev in events:
        assert ev.start_time is not None
        assert ev.end_time is not None
        assert ev.end_time >= ev.start_time
        assert ev.elapsed is not None
        assert ev.elapsed >= 0

    recorded = {
        (s["name"], s["status"])
        for s in get_run_timer("pt-1").summary_dict()["slowest_steps"]
    }
    assert recorded == {("Greet", "PASS"), ("Unknown Kw", "FAIL")}
    remove_run_timer("pt-1")


def test_junit_handler_flush_records_report_flush_and_indents_xml(tmp_path):
    import xml.etree.ElementTree as ET  # nosec B405
    from optics_framework.common.Junit_eventhandler import JUnitEventHandler

    out_path = tmp_path / "junit_output.xml"
    handler = JUnitEventHandler(out_path)
    timer = RunTimer()
    with bind_run_timer(timer):
        handler.flush()

    assert timer.summary_dict()["phases"]["report_flush"]["count"] == 1
    xml_text = out_path.read_text(encoding="utf-8")
    assert xml_text.startswith("<?xml version='1.0' encoding='utf-8'?>")
    assert ET.fromstring(xml_text).tag == "testsuites"  # nosec B314


def test_api_popup_guard_phases_and_session_eviction(tmp_path, fake_time):
    from optics_framework.common.error import OpticsError
    from optics_framework.common.session_manager import _release
    from optics_framework.common.timing import get_run_timer, peek_run_timer
    from tests.units.fakes import Layer, ScriptedModel, phone_keywords
    from tests.units.popup_helpers import rule

    popup = Layer(
        [Node("Notice", (10, 10)), Node("Close", (20, 20), closes=True)],
        hides=False,
    )
    phone = Phone([Node("Pay", (60, 80))], popup)
    notice_rule = rule(
        "Notice",
        check="before_every_step",
        detect={"text_contains": ["Notice"]},
        action={"type": "tap", "target": "Close"},
    )
    kw = phone_keywords(phone, tmp_path, rules=[notice_rule], llm=ScriptedModel())
    for drv in kw.action_keyword.driver.instances:
        drv.go_back = lambda event_name=None: None

    timer = get_run_timer("evict-1")
    assert peek_run_timer("evict-1") is timer
    with bind_run_timer(timer):
        kw.app_management.launch_app("com.example.app")
        kw.action_keyword.press_element("Pay")
        kw.action_keyword.go_back()
        kw.action_keyword.sleep("0")
        kw.app_management.close_and_terminate_app()
        try:
            kw.action_keyword.press_element("Missing")
        except OpticsError:
            pass

    phases = timer.summary_dict()["phases"]
    for name in (
        "driver_act",
        "capture",
        "capture_save",
        "wait",
        "self_heal",
        "popup_guard",
    ):
        assert name in phases

    _release("evict-1", None)
    assert peek_run_timer("evict-1") is None


def test_test_runner_records_wait_and_capture_save_on_failure(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from optics_framework.common.config_handler import Config
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.common.events import EventManager
    from optics_framework.common.models import (
        ElementData,
        KeywordNode,
        ModuleData,
        ModuleNode,
        TestCaseNode,
    )
    from optics_framework.common.runner.printers import NullResultPrinter
    from optics_framework.common.runner.test_runnner import TestRunner
    from tests.units.fakes import PhoneBuilder

    async def instant_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    config = Config(
        execution_output_path=str(tmp_path),
        capture_dir=str(tmp_path),
        halt_duration=0.05,
    )
    kw_node = KeywordNode(id="kw-1", name="Broken", params=[])
    mod_node = ModuleNode(id="mod-1", name="Mod", keywords_head=kw_node)
    tc_node = TestCaseNode(id="tc-1", name="TC", modules_head=mod_node)
    phone = Phone([Node("Pay", (60, 80))])
    optics = PhoneBuilder(phone, config)
    session = SimpleNamespace(
        session_id="fail-runner-1",
        test_cases=tc_node,
        modules=ModuleData(modules={"Mod": [("Broken", [])]}),
        elements=ElementData(),
        apis=None,
        config=config,
        optics=optics,
        driver=optics.get_driver(),
        event_sdk=SimpleNamespace(capture_event_with_screenshot=lambda *a, **k: None),
    )

    def broken():
        raise OpticsError(Code.E0201, message="missing")

    runner = TestRunner(
        session, {"broken": broken}, NullResultPrinter(), EventManager()
    )
    timer = RunTimer()
    with bind_run_timer(timer):
        result = asyncio.run(runner.execute_test_case("TC"))

    assert result is not None
    assert result.status == "FAIL"
    phases = timer.summary_dict()["phases"]
    assert "wait" in phases
    assert "capture_save" in phases


def test_write_time_report_runs_off_event_loop_and_ignores_oserror(tmp_path):
    import asyncio
    import threading
    from optics_framework.common.execution import _write_time_report

    thread_ids = []

    class RecordingTimer(RunTimer):
        def write_report(self, output_dir):
            thread_ids.append(threading.get_ident())
            return super().write_report(output_dir)

    main_id = threading.get_ident()
    ok_dir = tmp_path / "ok"
    asyncio.run(_write_time_report(RecordingTimer(), str(ok_dir)))
    assert thread_ids
    assert thread_ids[0] != main_id
    assert (ok_dir / "time_report.json").is_file()

    blocked_dir = tmp_path / "blocked"
    (blocked_dir / "time_report.json").mkdir(parents=True)
    asyncio.run(_write_time_report(RunTimer(), str(blocked_dir)))
    assert (blocked_dir / "time_report.json").is_dir()
