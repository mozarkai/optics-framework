"""Public-API contracts for event timestamps on KeywordExecutor and PytestRunner."""
import asyncio
import json
import time

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EntityType, Event, EventManager, EventStatus, EventSubscriber
from optics_framework.common.execution import KeywordExecutor
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.runner import test_runnner as test_runner_module
from optics_framework.helper.execute import DryRunRunner, ExecuteRunner, RunnerArgs


class _Session:
    session_id = "sess-ts"

    def __init__(self):
        self.keyword_lock = asyncio.Lock()


class _Runner:
    def __init__(self, keyword_map):
        self.keyword_map = keyword_map


class _Recorder(EventSubscriber):
    def __init__(self):
        self.events: list[Event] = []

    async def on_event(self, event: Event) -> None:
        self.events.append(event)


def _patch_backward_wall_clock(monkeypatch, wall_values: list[float], mono_values: list[float]) -> None:
    """Patch time.time and time.monotonic in test_runner so backward wall jumps are distinguishable from monotonic elapsed."""
    wall_iter = iter(wall_values)
    mono_iter = iter(mono_values)
    last_wall = wall_values[-1]
    last_mono = mono_values[-1]

    def fake_time():
        nonlocal last_wall
        last_wall = next(wall_iter, last_wall)
        return last_wall

    def fake_monotonic():
        nonlocal last_mono
        last_mono = next(mono_iter, last_mono)
        return last_mono

    monkeypatch.setattr(test_runner_module.time, "time", fake_time)
    monkeypatch.setattr(test_runner_module.time, "monotonic", fake_monotonic)


class _FakeKeywords:
    _pop_last_heal_info = ActionKeyword._pop_last_heal_info

    @staticmethod
    def _assert_step(_keyword, _element, look):
        return look()

    def ok_step(self, value: str) -> str:
        return value

    def failing_step(self) -> None:
        raise OpticsError(Code.E0201, message="Element missing")


def _write_project(tmp_path, modules_csv: str, test_cases_csv: str) -> None:
    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n"
        "  - appium:\n"
        "      enabled: true\n"
        '      url: "http://127.0.0.1:9/wd/hub"\n'
        "      capabilities: {platformName: Android}\n"
        "elements_sources:\n"
        "  - appium_find_element: {enabled: true}\n"
        "json_log: true\n",
        encoding="utf-8",
    )
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\n", encoding="utf-8")
    (tmp_path / "modules.csv").write_text(modules_csv, encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text(test_cases_csv, encoding="utf-8")


def _patch_keywords(monkeypatch) -> None:
    fake = _FakeKeywords()
    monkeypatch.setattr(OpticsBuilder, "build", lambda self, cls: fake if cls in (ActionKeyword, Verifier) else object())


class TestKeywordExecutorTimestamps:
    def test_pass_event_uses_monotonic_clock_for_elapsed(self, monkeypatch):
        async def run():
            manager = EventManager()
            recorder = _Recorder()
            manager.subscribe("rec", recorder)
            manager.start()
            _patch_backward_wall_clock(monkeypatch, [1000.0, 995.0], [10.0, 10.25])
            try:
                result = await KeywordExecutor("ok", ["hello"], manager).execute(
                    _Session(), _Runner({"ok": lambda value: value})
                )
                await manager.event_queue.join()
            finally:
                manager.stop()
            assert result == "hello"
            assert len(recorder.events) == 1
            event = recorder.events[0]
            assert event.status == EventStatus.PASS
            assert event.start_time == pytest.approx(1000.0)
            assert event.end_time == pytest.approx(995.0)
            assert event.elapsed == pytest.approx(0.25)

        asyncio.run(run())

    @pytest.mark.parametrize(
        ("keyword", "keyword_map"),
        [
            pytest.param("boom", {"boom": lambda: (_ for _ in ()).throw(RuntimeError("boom"))}, id="exception"),
            pytest.param("missing", {}, id="missing_keyword"),
        ],
    )
    def test_fail_event_includes_timestamps_and_monotonic_elapsed(self, monkeypatch, keyword, keyword_map):
        async def run():
            manager = EventManager()
            recorder = _Recorder()
            manager.subscribe("rec", recorder)
            manager.start()
            _patch_backward_wall_clock(monkeypatch, [200.0, 190.0], [50.0, 50.4])
            executor = KeywordExecutor(keyword, [], manager)
            session = _Session()
            runner = _Runner(keyword_map)
            try:
                with pytest.raises(OpticsError):
                    await executor.execute(session, runner)
                await manager.event_queue.join()
            finally:
                manager.stop()
            assert len(recorder.events) == 1
            event = recorder.events[0]
            assert event.status == EventStatus.FAIL
            assert event.start_time == pytest.approx(200.0)
            assert event.end_time == pytest.approx(190.0)
            assert event.elapsed == pytest.approx(0.4)

        asyncio.run(run())


class TestPytestRunnerTimestamps:
    def test_run_emits_timestamps_for_test_case_module_and_keyword(self, tmp_path, monkeypatch):
        _patch_keywords(monkeypatch)
        _write_project(
            tmp_path,
            "module_name,module_step,param_1\nPassMod,Ok Step,hi\nFailMod,Failing Step,\n",
            "test_case,test_step\nTC_Pass,PassMod\nTC_Fail,FailMod\n",
        )
        coro = ExecuteRunner(RunnerArgs(folder_path=str(tmp_path), runner="pytest", use_printer=False)).execute()
        with pytest.raises(OpticsError):
            asyncio.run(coro)

        events = json.loads((tmp_path / "execution_output" / "logs.json").read_text(encoding="utf-8"))
        for entity_type in (EntityType.TEST_CASE.value, EntityType.MODULE.value, EntityType.KEYWORD.value):
            running = [e for e in events if e["entity_type"] == entity_type and e["status"] == EventStatus.RUNNING.value]
            terminal = [
                e for e in events
                if e["entity_type"] == entity_type and e["status"] in (EventStatus.PASS.value, EventStatus.FAIL.value)
            ]
            assert running
            assert terminal
            for event in running:
                assert event["start_time"] is not None
            for event in terminal:
                assert event["start_time"] is not None
                assert event["end_time"] is not None
                assert event["elapsed"] is not None
                assert event["elapsed"] >= 0.0

    def test_elapsed_uses_monotonic_clock_when_wall_time_steps_back(self, tmp_path, monkeypatch):
        _patch_keywords(monkeypatch)
        _write_project(
            tmp_path,
            "module_name,module_step,param_1\nPassMod,Ok Step,hi\n",
            "test_case,test_step\nTC_Pass,PassMod\n",
        )
        # pytest.main also calls time.monotonic/time.time inside pytest; supply monotonic increments cleanly.
        mono_step = 100.0

        def fake_monotonic():
            nonlocal mono_step
            mono_step += 0.1
            return mono_step

        wall_step = 1_700_000_000.0

        def fake_time():
            nonlocal wall_step
            wall_step -= 1.0
            return wall_step

        monkeypatch.setattr(time, "monotonic", fake_monotonic)
        monkeypatch.setattr(time, "time", fake_time)

        asyncio.run(
            ExecuteRunner(RunnerArgs(folder_path=str(tmp_path), runner="pytest", use_printer=False)).execute()
        )
        events = json.loads((tmp_path / "execution_output" / "logs.json").read_text(encoding="utf-8"))
        terminal = [
            e for e in events
            if e["entity_type"] in (EntityType.TEST_CASE.value, EntityType.MODULE.value, EntityType.KEYWORD.value)
            and e["status"] == EventStatus.PASS.value
        ]
        assert len(terminal) == 3
        for event in terminal:
            assert event["end_time"] < event["start_time"]
            assert event["elapsed"] > 0.0

    def test_dry_run_emits_timestamps_on_keyword_pass_and_fail(self, tmp_path, monkeypatch):
        _patch_keywords(monkeypatch)
        _write_project(
            tmp_path,
            "module_name,module_step,param_1\nPassMod,Ok Step,hi\nBadMod,Not A Keyword,\n",
            "test_case,test_step\nTC_Pass,PassMod\nTC_Fail,BadMod\n",
        )
        coro = DryRunRunner(RunnerArgs(folder_path=str(tmp_path), runner="pytest", use_printer=False)).execute()
        with pytest.raises(OpticsError):
            asyncio.run(coro)

        events = json.loads((tmp_path / "execution_output" / "logs.json").read_text(encoding="utf-8"))
        kw_terminal = [
            e for e in events
            if e["entity_type"] == EntityType.KEYWORD.value
            and e["status"] in (EventStatus.PASS.value, EventStatus.FAIL.value)
        ]
        assert len(kw_terminal) == 2
        for event in kw_terminal:
            assert event["start_time"] is not None
            assert event["end_time"] is not None
            assert event["elapsed"] is not None
            assert event["elapsed"] >= 0.0
