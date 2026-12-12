"""Every surface treats a driver session the server dropped as E0106 / ERROR / session_lost.

Covers the four Part-2 surfaces from #1687 through both direct unit checks and a real local
WebDriver HTTP hub that drops an Appium session mid-step:
- ActionKeyword._act_on / detect_and_press: stops immediately without fallback or self-heal
- MCP / NL agent (agent_core.as_fail, AgentSession, mcp_server._guarded): session_lost + closes slot
- optics serve (expose_api._handle_execution_failure): structured HTTP 500 with code E0106 + ERROR event
- PytestRunner: ERROR status + E0106 across keyword, module, test case events and JUnit XML
"""
import asyncio
import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree  # nosec B405

import pytest
from fastapi.testclient import TestClient
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common import agent_core, expose_api, fallback
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EntityType, Event, EventStatus, EventSubscriber, get_event_manager
from optics_framework.common.models import ElementData, KeywordNode, ModuleData, ModuleNode
from optics_framework.common.models import TestCaseNode as _TestCaseNode
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.runner.test_runnner import PytestRunner
from optics_framework.common.session_manager import SessionManager
from optics_framework.engines.drivers.appium import Appium
from optics_framework.helper.execute import run_project
from tests.units.fakes import Node, Phone, phone_keywords

_ELEMENT = {"element-6066-11e4-a52e-4f735466cecf": "e1"}
_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAICAIAAABRUclSAAAAFElEQVR4nGP8//8/AwwwwVlU5wAANIUDDTHR7/kAAAAASUVORK5CYII="
_PAGE = (
    '<hierarchy rotation="0"><android.widget.EditText class="android.widget.EditText" '
    'text="Search" content-desc="" resource-id="in.app:id/search" bounds="[0,0][200,80]"/></hierarchy>'
)
_DEAD_W3C_404 = (404, {"value": {"error": "invalid session id", "message": "Session terminated", "stacktrace": ""}})


def _live_reply(path: str) -> Any:
    answers = {
        "/window/rect": {"x": 0, "y": 0, "width": 1080, "height": 2340},
        "/source": _PAGE,
        "/screenshot": _PNG,
        "/element": _ELEMENT,
        "/elements": [_ELEMENT],
        "/rect": {"x": 0, "y": 0, "width": 200, "height": 80},
        "/text": "Search",
        "/attribute/text": "Search",
        "/attribute/className": "android.widget.EditText",
        "/attribute/editable": "true",
    }
    return next((value for suffix, value in answers.items() if path.endswith(suffix)), None)


class _HubHandler(BaseHTTPRequestHandler):
    sessions = 0
    commands: list[str] = []
    reply: tuple[int, Any] = _DEAD_W3C_404
    live_for: int = 0

    def _route(self) -> tuple[int, Any]:
        cls = type(self)
        if self.command == "POST" and self.path == "/session":
            cls.sessions += 1
            return 200, {"value": {"sessionId": f"s{cls.sessions}", "capabilities": {"platformName": "Android"}}}
        if self.command == "DELETE":
            dropped = self.path == "/session/s1" and len(cls.commands) >= cls.live_for
            return cls.reply if dropped else (200, {"value": None})
        if self.path.startswith("/session/s1/"):
            cls.commands.append(f"{self.command} {self.path.removeprefix('/session/s1')}")
            return (200, {"value": _live_reply(self.path)}) if len(cls.commands) <= cls.live_for else cls.reply
        return 200, {"value": _live_reply(self.path)}

    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, body = self._route()
        payload = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *args: Any) -> None:
        pass


@contextlib.contextmanager
def _fake_appium_hub(live_for: int = 0, reply: tuple[int, Any] = _DEAD_W3C_404):
    """A local WebDriver HTTP server whose session answers ``live_for`` commands then drops."""
    commands: list[str] = []
    handler = type("Hub", (_HubHandler,), {"sessions": 0, "commands": commands, "reply": reply, "live_for": live_for})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", commands
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _appium_config(url: str) -> dict[str, Any]:
    return {
        "driver_sources": [{"appium": {"enabled": True, "url": url, "capabilities": {"platformName": "Android"}}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
    }


def _ensure_appium_loaded() -> None:
    """Appium must be imported so DriverInterface.__subclasses__() includes its dead-session detector."""
    assert Appium.is_dead_session_error(InvalidSessionIdException("gone")) is True


class _EventCollector(EventSubscriber):
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def on_event(self, event: Event) -> None:
        self.events.append(event)


# ---------------------------------------------------------------------------
# 1. ActionKeyword._act_on & detect_and_press
# ---------------------------------------------------------------------------


class TestActionKeywordDeadSession:
    @pytest.mark.parametrize(
        "exc_factory",
        [
            pytest.param(lambda: InvalidSessionIdException("session terminated"), id="raw InvalidSessionIdException"),
            pytest.param(
                lambda: OpticsError(Code.E0401, message="wrapped", cause=InvalidSessionIdException("session terminated")),
                id="E0401-wrapped dead session",
            ),
            pytest.param(lambda: OpticsError(Code.E0106, message="session ended"), id="E0106"),
        ],
    )
    def test_act_on_stops_immediately_without_trying_next_strategy_or_fallback(self, tmp_path, exc_factory):
        _ensure_appium_loaded()
        phone = Phone([Node("Search", (50, 50))])
        keywords = phone_keywords(phone, tmp_path, ocr=True)
        action = keywords.action_keyword

        calls = 0

        def dying_act(_located: Any) -> None:
            nonlocal calls
            calls += 1
            raise exc_factory()

        def run_step(combo: tuple[str, ...]) -> None:
            action._locate_and_act(combo[0], "enter_text", dying_act)

        with pytest.raises(OpticsError) as caught:
            fallback.run([["Search", "FallbackSearch"]], run_step, subject="enter_text")

        assert caught.value.code == Code.E0106
        assert calls == 1

    def test_act_on_does_not_advance_param_fallback_ladder_on_raw_dead_session(self, tmp_path):
        _ensure_appium_loaded()
        phone = Phone([Node("First", (40, 40)), Node("Second", (60, 60))])
        action = phone_keywords(phone, tmp_path).action_keyword
        tried: list[str] = []

        def dying_act(_located: Any) -> None:
            raise InvalidSessionIdException("session terminated")

        def run_one(combo: tuple[str, ...]) -> None:
            target = combo[0]
            tried.append(target)
            action._locate_and_act(target, "enter_text", dying_act)

        with pytest.raises(OpticsError) as caught:
            fallback.run([["First", "Second"]], run_one, subject="enter_text")

        assert caught.value.code == Code.E0106
        assert tried == ["First"]

    def test_detect_and_press_propagates_dead_session_instead_of_passing(self, tmp_path, monkeypatch):
        _ensure_appium_loaded()
        phone = Phone([Node("Popup", (50, 50))])
        action = phone_keywords(phone, tmp_path).action_keyword

        def dead_validate(*_args: Any, **_kwargs: Any) -> bool:
            raise InvalidSessionIdException("session terminated")

        monkeypatch.setattr(action.verifier, "validate_screen", dead_validate)

        with pytest.raises(OpticsError) as caught:
            action.detect_and_press("Popup", timeout="1")

        assert caught.value.code == Code.E0106

    def test_act_on_still_advances_strategy_on_live_webdriver_error(self, tmp_path):
        _ensure_appium_loaded()
        phone = Phone([Node("Pay", (60, 80))])
        action = phone_keywords(phone, tmp_path, ocr=True).action_keyword
        attempts = 0

        def flaky_act(_located: Any) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise WebDriverException("element click intercepted")
            return "clicked"

        result = action._locate_and_act("Pay", "press_element", flaky_act)

        assert result == "clicked"
        assert attempts == 2

    def test_fake_hub_drop_during_enter_text_raises_e0106_without_retry(self, tmp_path):
        """Appium locates the element (cmd #1), then the hub drops on click/send_keys (cmd #2)."""
        with _fake_appium_hub(live_for=1) as (url, commands):
            manager = SessionManager()
            cfg = Config(**_appium_config(url), execution_output_path=str(tmp_path))
            sid = manager.create_session(cfg, None, None, None, None)
            try:
                session = manager.get_session(sid)
                action = ActionKeyword(session.optics)
                session.optics.get_driver().launch_app()
                tried: list[str] = []

                def step(combo: tuple[str, ...]) -> None:
                    target = combo[0]
                    tried.append(target)
                    action.enter_text(target, "hello")

                with pytest.raises(OpticsError) as caught:
                    fallback.run([["Search", "BackupSearch"]], step, subject="enter_text")

                assert caught.value.code == Code.E0106
                assert tried == ["Search"]
                assert len(commands) >= 2
            finally:
                manager.terminate_session(sid)


# ---------------------------------------------------------------------------
# 2. MCP / NL agent (agent_core.as_fail, AgentSession, mcp_server._guarded)
# ---------------------------------------------------------------------------


class TestMcpAndAgentCoreDeadSession:
    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(InvalidSessionIdException("session terminated"), id="raw InvalidSessionIdException"),
            pytest.param(
                OpticsError(Code.E0401, message="Go Back failed", cause=InvalidSessionIdException("session terminated")),
                id="E0401-wrapped dead session",
            ),
            pytest.param(OpticsError(Code.E0106, message="session ended"), id="E0106"),
        ],
    )
    def test_as_fail_classifies_dead_sessions_as_session_lost(self, exc):
        _ensure_appium_loaded()
        fail = agent_core.as_fail(exc, keyword="go_back")

        assert fail.kind == "session_lost"
        assert fail.code == Code.E0106
        assert str(fail) == "the driver session ended."

    def test_as_fail_keeps_non_dead_webdriver_error_as_other(self):
        _ensure_appium_loaded()
        fail = agent_core.as_fail(WebDriverException("unknown command"), keyword="go_back")

        assert fail.kind == "other"
        assert fail.code is None

    def test_agent_session_run_and_read_raise_session_lost_on_raw_dead_session(self):
        _ensure_appium_loaded()

        async def dying_read(_png: bytes | None) -> list[dict[str, Any]]:
            raise InvalidSessionIdException("session terminated")

        async def dying_run(_keyword: str, _params: dict[str, Any]) -> tuple[Any, str | None]:
            raise InvalidSessionIdException("session terminated")

        session = agent_core.AgentSession(keywords={}, read=dying_read, run=dying_run)

        run_coro = session._run("go_back", {}, ())
        with pytest.raises(agent_core.Fail) as run_err:
            asyncio.run(run_coro)
        assert (run_err.value.kind, run_err.value.code) == ("session_lost", Code.E0106)

        read_coro = session._read()
        with pytest.raises(agent_core.Fail) as read_err:
            asyncio.run(read_coro)
        assert (read_err.value.kind, read_err.value.code) == ("session_lost", Code.E0106)

    def test_mcp_guarded_closes_dead_session_on_raw_and_wrapped_dead_errors(self, monkeypatch):
        pytest.importorskip("fastmcp")
        from optics_framework.helper import mcp_server

        _ensure_appium_loaded()
        monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
        ended: list[tuple[str, bool]] = []

        async def fake_end(sid: str, lost: bool = False, why: str = "") -> None:
            ended.append((sid, lost))
            mcp_server._STATES.pop(sid, None)

        monkeypatch.setattr(mcp_server, "_end", fake_end)

        async def no_shot() -> bytes:
            raise AssertionError("not called")

        for sid, exc in (
            ("s-raw", InvalidSessionIdException("session terminated")),
            ("s-wrapped", OpticsError(Code.E0401, message="failed", cause=InvalidSessionIdException("gone"))),
        ):
            slot = mcp_server._Slot(SimpleNamespace(refs=SimpleNamespace(latest=None)), no_shot, owner="client")
            monkeypatch.setitem(mcp_server._STATES, sid, slot)
            monkeypatch.setitem(expose_api.session_manager.sessions, sid, SimpleNamespace())

            async def failing_work(_sid: str, _slot: Any, err: BaseException = exc) -> Any:
                raise err

            reply = asyncio.run(mcp_server._guarded(sid, failing_work))
            assert reply.is_error is True
            assert "driver session ended" in reply.content[0].text
            assert sid not in mcp_server._STATES

        assert ended == [("s-raw", True), ("s-wrapped", True)]

    def test_fake_hub_drop_through_mcp_guarded_closes_dead_session(self, monkeypatch):
        """Real Appium session via expose_api.execute_keyword wrapped in mcp_server._guarded."""
        pytest.importorskip("fastmcp")
        from optics_framework.helper import mcp_server

        monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
        with _fake_appium_hub(live_for=0) as (url, _commands):
            sid = expose_api.session_manager.create_session(Config(**_appium_config(url)), None, None, None, None)
            try:
                session = expose_api.session_manager.get_session(sid)
                session.optics.get_driver().launch_app()

                async def no_shot() -> bytes:
                    raise AssertionError("not called")

                slot = mcp_server._Slot(
                    SimpleNamespace(refs=SimpleNamespace(latest=None), steps=[], recorder=agent_core.Recorder({})),
                    no_shot,
                    owner="client",
                )
                monkeypatch.setitem(mcp_server._STATES, sid, slot)

                async def run_go_back(session_id: str, _slot: Any) -> Any:
                    req = expose_api.ExecuteRequest(mode=expose_api.MODE_KEYWORD, keyword="Go Back", params=[])
                    return await expose_api.execute_keyword(session_id, req)

                reply = asyncio.run(mcp_server._guarded(sid, run_go_back))
                assert reply.is_error is True
                assert "driver session ended" in reply.content[0].text
                assert sid not in mcp_server._STATES
                assert expose_api.session_manager.get_session(sid) is None
            finally:
                mcp_server._STATES.pop(sid, None)
                expose_api.session_manager.terminate_session(sid)


# ---------------------------------------------------------------------------
# 3. optics serve (expose_api._handle_execution_failure)
# ---------------------------------------------------------------------------


class TestExposeApiDeadSession:
    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(InvalidSessionIdException("session terminated"), id="raw InvalidSessionIdException"),
            pytest.param(
                OpticsError(Code.E0401, message="wrapped", cause=InvalidSessionIdException("session terminated")),
                id="E0401-wrapped dead session",
            ),
            pytest.param(OpticsError(Code.E0106, message="session ended"), id="E0106"),
        ],
    )
    def test_handle_execution_failure_returns_structured_e0106_and_error_event(self, exc):
        _ensure_appium_loaded()
        sid = expose_api.session_manager.create_session(Config(), None, None, None, None)
        try:
            session = expose_api.session_manager.get_session(sid)
            coro = expose_api._handle_execution_failure(exc, session, "exec-1", "Go Back")
            with pytest.raises(expose_api.HTTPException) as caught:
                asyncio.run(coro)

            assert caught.value.status_code == 500
            assert isinstance(caught.value.detail, dict)
            assert caught.value.detail["code"] == str(Code.E0106)
            event = session.event_queue.get_nowait()
            assert event["status"] == expose_api.STATUS_ERROR
        finally:
            expose_api.session_manager.terminate_session(sid)

    def test_handle_execution_failure_keeps_plain_500_and_fail_event_for_other_errors(self):
        _ensure_appium_loaded()
        sid = expose_api.session_manager.create_session(Config(), None, None, None, None)
        try:
            session = expose_api.session_manager.get_session(sid)
            coro = expose_api._handle_execution_failure(RuntimeError("boom"), session, "exec-2", "Go Back")
            with pytest.raises(expose_api.HTTPException) as caught:
                asyncio.run(coro)

            assert caught.value.status_code == 500
            assert isinstance(caught.value.detail, str)
            event = session.event_queue.get_nowait()
            assert event["status"] == expose_api.STATUS_FAIL
        finally:
            expose_api.session_manager.terminate_session(sid)

    def test_fake_hub_drop_on_optics_serve_action_returns_e0106_payload(self):
        """Real POST /v1/sessions/{sid}/action calling Go Back against a fake hub that drops on cmd #1."""
        client = TestClient(expose_api.app)
        with _fake_appium_hub(live_for=0) as (url, _commands):
            sid = expose_api.session_manager.create_session(Config(**_appium_config(url)), None, None, None, None)
            try:
                session = expose_api.session_manager.get_session(sid)
                session.optics.get_driver().launch_app()

                resp = client.post(
                    f"/v1/sessions/{sid}/action",
                    json={"mode": "keyword", "keyword": "Go Back", "params": []},
                )

                assert resp.status_code == 500
                detail = resp.json()["detail"]
                assert isinstance(detail, dict)
                assert detail["code"] == str(Code.E0106)
            finally:
                expose_api.session_manager.terminate_session(sid)


# ---------------------------------------------------------------------------
# 4. PytestRunner (_queue_event_fail / _handle_keyword_fail / _end_test_case)
# ---------------------------------------------------------------------------


class TestPytestRunnerDeadSession:
    def _make_pytest_runner(self, kw_func):
        kw_node = KeywordNode(name="Go Back", params=[])
        mod_node = ModuleNode(name="Nav", keywords_head=kw_node)
        tc_node = _TestCaseNode(name="DropCase", modules_head=mod_node)
        session_id = expose_api.session_manager.create_session(
            Config(), tc_node, ModuleData(modules={"Nav": [("Go Back", [])]}), ElementData(), None
        )
        session = expose_api.session_manager.get_session(session_id)
        em = get_event_manager(session_id)
        runner = PytestRunner(
            session=session,
            keyword_map={"go_back": kw_func},
            event_manager=em,
            popup_run=PopupRun(),
            heals=HealRecord(),
        )
        return session_id, em, runner

    @pytest.mark.parametrize(
        ("exc", "expected_status", "expected_code"),
        [
            pytest.param(InvalidSessionIdException("session terminated"), EventStatus.ERROR, Code.E0106, id="raw dead"),
            pytest.param(OpticsError(Code.E0106, message="session ended"), EventStatus.ERROR, Code.E0106, id="E0106"),
            pytest.param(
                OpticsError(Code.E0401, message="wrapped", cause=InvalidSessionIdException("gone")),
                EventStatus.ERROR,
                Code.E0106,
                id="wrapped dead",
            ),
            pytest.param(OpticsError(Code.E0201, message="not found"), EventStatus.FAIL, Code.E0201, id="normal miss"),
        ],
    )
    def test_pytest_runner_emits_error_and_e0106_for_dead_session_events(self, exc, expected_status, expected_code):
        _ensure_appium_loaded()

        def kw():
            raise exc

        session_id, em, runner = self._make_pytest_runner(kw)
        collector = _EventCollector()
        em.subscribe("collector", collector)
        try:
            with pytest.raises(pytest.fail.Exception):
                runner.execute_test_case_sync("DropCase", dry_run=False)

            by_type = {ev.entity_type: ev for ev in collector.events if ev.status != EventStatus.RUNNING}
            assert by_type[EntityType.KEYWORD].status == expected_status
            assert by_type[EntityType.KEYWORD].code == str(expected_code)
            assert by_type[EntityType.MODULE].status == expected_status
            assert by_type[EntityType.MODULE].code == str(expected_code)
            assert by_type[EntityType.TEST_CASE].status == expected_status
            assert by_type[EntityType.TEST_CASE].code == str(expected_code)
        finally:
            expose_api.session_manager.terminate_session(session_id)

    def test_fake_hub_drop_under_pytest_runner_writes_junit_error_e0106(self, tmp_path, monkeypatch):
        """Full run_project(..., runner='pytest') against a fake Appium hub that drops on Go Back."""
        monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
        with _fake_appium_hub(live_for=0) as (url, _commands):
            project = tmp_path / "proj"
            project.mkdir()
            (project / "config.yaml").write_text(
                f"driver_sources:\n"
                f"  - appium:\n"
                f"      enabled: true\n"
                f"      url: {url}\n"
                f"      capabilities:\n"
                f"        platformName: Android\n"
                f"elements_sources:\n"
                f"  - appium_find_element:\n"
                f"      enabled: true\n",
                encoding="utf-8",
            )
            (project / "test_cases.csv").write_text("test_case,test_step\nDropCase,Nav\n", encoding="utf-8")
            (project / "modules.csv").write_text(
                "module_name,module_step\nNav,Launch App\nNav,Go Back\n",
                encoding="utf-8",
            )

            project_dir = str(project)
            with pytest.raises(OpticsError):
                run_project(project_dir, runner="pytest", use_printer=False)

            report = ElementTree.parse(project / "execution_output" / "junit_output.xml")
            error_el = report.find(".//testcase[@name='DropCase']/error")
            failure_el = report.find(".//testcase[@name='DropCase']/failure")
            assert error_el is not None, ElementTree.tostring(report.getroot(), encoding="unicode")
            assert failure_el is None
            assert error_el.get("code") == str(Code.E0106)
