"""Tests for extending on-screen error detection across Verifier, PytestRunner, serve, MCP, live, and generate."""
from __future__ import annotations

import ast
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from optics_framework.api.keywords import build_keywords
from optics_framework.api.verifier import Verifier
from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.error_detection import ON_SCREEN_ERROR_CASE
from optics_framework.common.events import EventManager
from optics_framework.common.models import ElementData, ErrorDefinitions, KeywordNode, ModuleData, ModuleNode
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.runner.test_runnner import PytestRunner
from optics_framework.common.strategies import ScreenText
from optics_framework.helper.execute import run_project
from optics_framework.helper.generate import generate_test_file
from optics_framework.helper.live import LiveController
from optics_framework.helper.mcp_server import _devices_config, _reachable, _session_config

_ERR_TEXT = "Internal Server Error"
_ERR_CSV = "error_definitions.csv"
_ADD_ERR = "add_error_definitions"
_CAP_DETECT = "capture_and_detect"
_MATCH = "match_string"
RULES_CSV = (
    f"error_code,{_MATCH},description,severity\n"
    f"E500,{_ERR_TEXT},Server crashed,critical\n"
)


def _write_project(root, *, with_teardown: bool = False) -> None:
    (root / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n", encoding="utf-8")
    cases = "test_case,test_step\nCheckout,PassMod\n"
    modules = "module_name,module_step,param_1,param_2\nPassMod,Evaluate,${ok},1\n"
    if with_teardown:
        cases += "Suite Teardown,TeardownMod\n"
        modules += "TeardownMod,Evaluate,${done},1\n"
    (root / "test_cases.csv").write_text(cases, encoding="utf-8")
    (root / "modules.csv").write_text(modules, encoding="utf-8")
    (root / "elements.csv").write_text("Element_Name,Element_ID\nbtn,id:ok\n", encoding="utf-8")


def _stub_device_builder(monkeypatch) -> None:
    for method in ("get_driver", "get_element_source", "get_image_detection", "get_text_detection"):
        monkeypatch.setattr(OpticsBuilder, method, lambda _self: MagicMock())


def _fake_verifier(session, screen_text: str = f"<div>{_ERR_TEXT}</div>") -> Verifier:
    builder = MagicMock()
    builder.session = session
    builder.session_config = SimpleNamespace(save_captures=False, capture_dir=None)
    builder.event_sdk = MagicMock()
    verifier = Verifier(builder)
    verifier.strategy_manager = MagicMock()
    verifier.strategy_manager.read_screen_text.return_value = ScreenText(
        text=screen_text,
        page_source=screen_text,
        timestamp="2026-01-01T00:00:00",
    )
    return verifier


def test_verifier_error_definitions_and_capture_across_device_group():
    child = SimpleNamespace(devices={}, error_definitions=None)
    group = SimpleNamespace(devices={"PH1": child}, error_definitions=None)
    child.group = group
    verifier = _fake_verifier(child)

    verifier.add_error_definitions(json.dumps({"E500": {_MATCH: _ERR_TEXT, "severity": "critical"}}))
    verifier.add_error_definitions(ErrorDefinitions(errors={"E404": [{_MATCH: "Not Found"}]}))

    assert group.error_definitions is child.error_definitions
    assert set(group.error_definitions.get_all()) == {"E500", "E404"}
    found = verifier.capture_and_detect(context_label="mcp_check", test_case="Checkout")
    assert len(found) == 1
    assert (found[0]["error_code"], found[0]["detected_at"], found[0]["test_case"]) == ("E500", "mcp_check", "Checkout")


@pytest.mark.parametrize("bad_input", ["{bad json", {"": {_MATCH: "x"}}, {"E1": {_MATCH: ""}}, {"E1": {_MATCH: None}}])
def test_verifier_rejects_invalid_error_definitions(bad_input):
    verifier = _fake_verifier(SimpleNamespace(devices={}, error_definitions=None))
    with pytest.raises(OpticsError) as exc:
        verifier.add_error_definitions(bad_input)
    assert exc.value.code == Code.E0501


def test_verifier_capture_and_detect_returns_empty_when_unconfigured_or_screen_fails():
    session = SimpleNamespace(devices={}, error_definitions=None)
    verifier = _fake_verifier(session)
    assert verifier.capture_and_detect() == []

    verifier.add_error_definitions({"E500": {_MATCH: _ERR_TEXT}})
    assert verifier.capture_and_detect()
    verifier.add_error_definitions({"E500": []})
    assert verifier.capture_and_detect() == []

    verifier.add_error_definitions({"E500": {_MATCH: _ERR_TEXT}})
    verifier.strategy_manager.read_screen_text.side_effect = RuntimeError("driver lost")
    assert verifier.capture_and_detect() == []
    assert verifier.capture_and_detect(raise_on_error="False") == []
    with pytest.raises(RuntimeError):
        verifier.capture_and_detect(raise_on_error=True)
    with pytest.raises(RuntimeError):
        verifier.capture_and_detect(raise_on_error="True")


def test_pytest_runner_detects_end_of_run_screen_error(tmp_path, monkeypatch):
    _write_project(tmp_path)
    (tmp_path / _ERR_CSV).write_text(RULES_CSV, encoding="utf-8")

    monkeypatch.setattr(PytestRunner, "_screens", lambda self: [(None, SimpleNamespace())])
    monkeypatch.setattr(PytestRunner, "_screen_readable", lambda self, _screen: True)
    strategy = MagicMock()
    strategy.screenshot_strategies = []
    strategy.read_screen_text.return_value = ScreenText(
        text=_ERR_TEXT, page_source=f"<p>{_ERR_TEXT}</p>", timestamp="ts1",
    )
    monkeypatch.setattr(PytestRunner, "_strategy_manager", lambda self, _screen: strategy)

    assert run_project(str(tmp_path), runner="pytest", use_printer=False) is False
    detected_files = sorted((tmp_path / "execution_output").glob("detected_errors_*.json"))
    assert len(detected_files) == 1
    payload = json.loads(detected_files[0].read_text(encoding="utf-8"))
    assert [item["error_code"] for item in payload["detected"]] == ["E500"]
    junit = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    assert ON_SCREEN_ERROR_CASE in junit


def test_pytest_runner_captures_once_before_suite_teardown_and_skips_dry_run(tmp_path, monkeypatch):
    _write_project(tmp_path, with_teardown=True)
    (tmp_path / _ERR_CSV).write_text(RULES_CSV, encoding="utf-8")
    events: list[str] = []

    orig_process = PytestRunner._process_test_case

    async def tracked_process(self, test_case: str, dry_run: bool = False):
        events.append(f"case:{test_case}:dry={dry_run}")
        return await orig_process(self, test_case, dry_run=dry_run)

    async def fake_capture(self):
        events.append("capture")

    monkeypatch.setattr(PytestRunner, "_process_test_case", tracked_process)
    monkeypatch.setattr(PytestRunner, "_capture_end_of_run_artifacts", fake_capture)

    assert run_project(str(tmp_path), runner="pytest", use_printer=False) is True
    assert events == ["case:Checkout:dry=False", "capture", "case:Suite Teardown:dry=False"]

    events.clear()
    from optics_framework.common.models import TestCaseNode as _CaseNode

    modules = ModuleData(modules={"PassMod": [("Evaluate", ["${ok}", "1"])]})
    case = _CaseNode(
        name="Checkout",
        modules_head=ModuleNode(name="PassMod", keywords_head=KeywordNode(name="Evaluate", params=["${ok}", "1"])),
    )
    session_id = expose_api.session_manager.create_session(
        Config(), case, modules, ElementData(elements={"ok": ["0"]}), None,
    )
    try:
        session = expose_api.session_manager.get_session(session_id)
        runner = PytestRunner(
            session,
            build_keywords(session, device=False).keyword_map,
            EventManager(),
            popup_run=MagicMock(),
            heals=MagicMock(),
        )
        asyncio.run(runner.dry_run_all())
    finally:
        expose_api.session_manager.terminate_session(session_id)
    assert "capture" not in events


def test_serve_start_session_and_put_error_definitions(monkeypatch):
    async def _no_launch(_sid: str) -> str:
        return "fake-driver"

    monkeypatch.setattr(expose_api, "_launched", _no_launch)

    async def run():
        cfg = expose_api.SessionConfig(
            error_definitions={"E500": {_MATCH: _ERR_TEXT, "severity": "critical"}}
        )
        res = await expose_api.start_session(cfg)
        try:
            session = expose_api.session_manager.get_session(res.session_id)
            assert session.error_definitions.get_all()["E500"][0][_MATCH] == _ERR_TEXT

            updated = await expose_api.replace_error_definitions(
                res.session_id,
                expose_api.ErrorDefinitionsUpdate(error_definitions={"E503": {_MATCH: "Service Unavailable"}}),
            )
            assert updated == {"error_definitions": 1}
            assert set(session.error_definitions.get_all()) == {"E503"}

            bad_call = expose_api.replace_error_definitions(
                res.session_id,
                expose_api.ErrorDefinitionsUpdate(error_definitions={"BAD": {_MATCH: ""}}),
            )
            with pytest.raises(HTTPException) as exc:
                await bad_call
            assert exc.value.status_code == 400
            assert set(session.error_definitions.get_all()) == {"E503"}
        finally:
            await expose_api.delete_session(res.session_id)

    asyncio.run(run())


def test_mcp_surfaces_error_definitions_and_verifier_keywords(monkeypatch):
    reachable = _reachable()
    assert {_ADD_ERR, _CAP_DETECT} <= reachable.keys()

    defs = {"E500": {_MATCH: _ERR_TEXT}}
    cfg = _session_config("selenium", "", {}, None, error_definitions=defs)
    assert cfg.error_definitions == defs
    grouped, _ = _devices_config({}, {}, error_definitions=defs)
    assert grouped.error_definitions == defs

    _stub_device_builder(monkeypatch)
    sid = expose_api.session_manager.create_session(Config(), None, None, None, None)
    try:
        session = expose_api.session_manager.get_session(sid)
        keywords = build_keywords(session, device=True)
        keywords.keyword_map[_ADD_ERR](json.dumps(defs))
        assert set(session.error_definitions.get_all()) == {"E500"}
    finally:
        expose_api.session_manager.terminate_session(sid)


def test_live_controller_loads_error_definitions_and_registers_keywords(tmp_path, monkeypatch):
    _write_project(tmp_path)
    (tmp_path / _ERR_CSV).write_text(RULES_CSV, encoding="utf-8")
    _stub_device_builder(monkeypatch)

    controller = LiveController(str(tmp_path))
    try:
        assert controller.session.error_definitions.get_all()["E500"][0][_MATCH] == _ERR_TEXT
        keywords = build_keywords(controller.session, device=True)
        assert {_ADD_ERR, _CAP_DETECT} <= keywords.keyword_map.keys()

        monkeypatch.setattr(controller, "supports_device_switching", lambda: True)
        controller.switch_device("emulator-5554")
        assert controller.session.error_definitions.get_all()["E500"][0][_MATCH] == _ERR_TEXT
    finally:
        controller.manager.terminate_session(controller.session_id)


@pytest.mark.parametrize("framework", ["pytest", "robot"])
def test_generate_emits_error_detection_only_when_definitions_present(tmp_path, framework):
    _write_project(tmp_path)
    ext = "py" if framework == "pytest" else "robot"

    generate_test_file(str(tmp_path), framework=framework)
    plain = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.{ext}").read_text(encoding="utf-8")
    assert _ADD_ERR not in plain
    assert "Add Error Definitions" not in plain
    assert _CAP_DETECT not in plain
    assert "Capture And Detect Errors" not in plain

    (tmp_path / _ERR_CSV).write_text(RULES_CSV, encoding="utf-8")
    generate_test_file(str(tmp_path), framework=framework)
    with_errors = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.{ext}").read_text(encoding="utf-8")
    assert _ERR_TEXT in with_errors
    if framework == "pytest":
        ast.parse(with_errors)
        assert "optics.add_error_definitions(SESSION_DATA['error_definitions'])" in with_errors
        assert "optics.capture_and_detect(raise_on_error=True)" in with_errors
    else:
        assert "Add Error Definitions" in with_errors
        assert "Capture And Detect Errors" in with_errors
        assert "Should Be Empty" in with_errors


def test_generate_pytest_single_device_and_quit_teardown_order(tmp_path):
    _write_project(tmp_path)
    (tmp_path / "config.yaml").write_text(
        "devices:\n  phone:\n    driver_sources: [{appium: {enabled: true}}]\n    elements_sources: []\n",
        encoding="utf-8",
    )
    (tmp_path / _ERR_CSV).write_text(RULES_CSV, encoding="utf-8")
    generate_test_file(str(tmp_path), framework="pytest", on=["phone"])
    single_dev = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
    ast.parse(single_dev)
    assert "in ['phone']" in single_dev

    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "PassMod,Evaluate,${ok},1\n"
        "Quit,Evaluate,${dismissed},1\n"
        "detected,Evaluate,${hit},1\n"
        "CloseMod,Close And Terminate App,,\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\nCheckout,PassMod\nCheckout,Quit\nCheckout,detected\nSuite Teardown,CloseMod\n",
        encoding="utf-8",
    )
    generate_test_file(str(tmp_path), framework="pytest", on=["phone"])
    with_quit = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
    ast.parse(with_quit)
    close_start = with_quit.index("def closemod(optics: Optics)")
    close_body = with_quit[close_start:]
    assert close_body.index("_check_on_screen_errors(optics)") < close_body.index("optics.close_and_terminate_app()")
    assert "def quit(optics: Optics)" in with_quit
    assert "_check_on_screen_errors(optics)" not in with_quit[with_quit.index("def quit(optics: Optics)"):close_start]
    assert "def detected_2(optics: Optics)" in with_quit

    generate_test_file(str(tmp_path), framework="robot", on=["phone"])
    robot_quit = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.robot").read_text(encoding="utf-8")
    close_robot = robot_quit[robot_quit.index("\nCloseMod\n"):]
    assert close_robot.index("Check On Screen Errors") < close_robot.index("Close And Terminate App")
