import http.server
import os
import tempfile
import textwrap
import threading
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.helper import live as live_mod
from optics_framework.helper.live import LiveController
from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.error import OpticsError, Code

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _project(body: str) -> str:
    """Create a temp project dir containing a config.yaml with ``body``."""
    d = tempfile.mkdtemp(prefix="optics_live_test_")
    with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return d


_PLAYWRIGHT = """
driver_sources:
  - playwright: {enabled: true, capabilities: {browser: chromium}}
elements_sources:
  - playwright_find_element: {enabled: true}
"""


class TestComposeConfig:
    def test_missing_config_raises_guidance(self):
        empty = tempfile.mkdtemp(prefix="optics_live_test_")
        with pytest.raises(OpticsError) as exc:
            live_mod._compose_config(empty)
        assert exc.value.code == Code.E0501
        assert "needs a config.yaml" in exc.value.message


    @pytest.mark.parametrize(("extra", "expected"), [("", True), ("ocr_while_waiting: false\n", False)], ids=["omitted", "off"])
    def test_ocr_while_waiting_in_config_yaml_reaches_the_live_session(self, extra, expected):
        assert live_mod._compose_config(_project(_PLAYWRIGHT + extra)).ocr_while_waiting is expected


class TestConfigErrorSurfacing:

    def test_unrelated_malformed_yaml_is_skipped(self):
        # A non-config YAML with a syntax error should NOT abort; the real config still loads.
        d = _project(_PLAYWRIGHT)
        with open(os.path.join(d, "testdata.yaml"), "w", encoding="utf-8") as fh:
            fh.write(": : not valid : :\n")
        cfg = live_mod._compose_config(d)
        assert live_mod._enabled_drivers(cfg) == ["playwright"]

    def test_optics_live_stops_on_a_bad_popup_rule_naming_the_rule_field_and_value(self, capsys):
        d = _project(_PLAYWRIGHT + """
popup_rules:
  - {name: Rate Us, detect: {text_contains: [rate us]}, action: {type: swipe, target: Later}}
""")
        with pytest.raises(SystemExit) as exc:
            live_mod.live_main(d)
        assert exc.value.code == 1
        error = capsys.readouterr().err
        assert "popup_rules['Rate Us'].action.type" in error
        assert "'swipe'" in error


class TestApiOnlyLiveMode:
    _API_ONLY = """
    driver_sources:
      - playwright: {enabled: false}
    elements_sources:
      - playwright_find_element: {enabled: false}
    """

    def test_api_only_live_session_runs_flow_and_api_keywords(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            project_dir = _project(self._API_ONLY)
            port = server.server_address[1]
            api_path = os.path.join(project_dir, "api.yaml")
            with open(api_path, "w", encoding="utf-8") as fh:
                fh.write(
                    textwrap.dedent(
                        f"""
                        api:
                          collections:
                            health:
                              name: "Health API"
                              base_url: "http://127.0.0.1:{port}"
                              apis:
                                ping:
                                  name: "Ping"
                                  endpoint: "/ping"
                                  request:
                                    method: GET
                                  expected_result:
                                    expected_status: 200
                        """
                    )
                )
            with open(os.path.join(project_dir, "modules.yaml"), "w", encoding="utf-8") as fh:
                fh.write(
                    "Modules:\n"
                    "  - CallPing:\n"
                    "      - Invoke API health.ping\n"
                    "  - Tap:\n"
                    "      - Press Element login\n"
                )
            ctrl = LiveController(project_dir)
            try:
                from optics_framework.common.runner.data_reader import YAMLDataReader

                ctrl.session.apis = YAMLDataReader().read_api_data(api_path)
                assert ctrl.has_driver is False
                assert ctrl.active_target() == "no-driver"
                names = ctrl.keyword_names()
                assert "invoke_api" in names
                assert "evaluate" in names
                assert "condition" in names
                assert "press_element" not in names

                eval_res = ctrl.run_keyword("evaluate ${val} 1+1")
                assert eval_res.status == live_mod.ActionStatus.PASS
                assert eval_res.value == 2

                cond_res = ctrl.run_keyword("condition True CallPing")
                assert cond_res.status == live_mod.ActionStatus.PASS

                api_res = ctrl.run_keyword("invoke_api health.ping")
                assert api_res.status == live_mod.ActionStatus.PASS
                assert api_res.value["status_code"] == 200
                assert api_res.value["body"] == {"ok": True}

                mod_res = ctrl.run_keyword("condition True Tap")
                assert mod_res.status != live_mod.ActionStatus.PASS
                assert "needs an enabled driver" in mod_res.message
            finally:
                ctrl.teardown()
        finally:
            server.shutdown()
            server.server_close()

    @pytest.mark.parametrize(
        ("cmd", "expected_kw"),
        [
            ("press_element", "press_element"),
            ("press_element ${login}", "press_element"),
            ("Press Element login", "press_element"),
            ("launch_app", "launch_app"),
            ("validate_element", "validate_element"),
            ("Press By Coordinates 10 20", "press_by_coordinates"),
            ("Get Interactive Elements", "get_interactive_elements"),
            ("Swipe Until Element Appears x", "swipe_until_element_appears"),
        ],
    )
    def test_no_driver_screen_keyword_says_needs_driver(self, cmd, expected_kw):
        ctrl = LiveController(_project(self._API_ONLY))
        try:
            res = ctrl.run_keyword(cmd)
            assert res.status != live_mod.ActionStatus.PASS
            assert expected_kw in res.message
            assert "needs an enabled driver" in res.message
            assert "Unknown keyword" not in res.message
        finally:
            ctrl.teardown()

    def test_no_driver_screenshot_and_nl_say_need_driver(self):
        ctrl = LiveController(
            _project(
                self._API_ONLY.rstrip()
                + "\n    llm_models:\n      - openai: {enabled: true}\n"
            )
        )
        try:
            assert ctrl.natural_language_available() is False
            with pytest.raises(OpticsError) as exc:
                ctrl.capture_screenshot()
            assert exc.value.code == Code.E0501
            assert "needs an enabled driver" in exc.value.message

            summary = ctrl.run_natural_language("tap login", lambda _step: None)
            assert summary.status == live_mod.NLRunStatus.FAIL
            assert "needs an enabled driver" in summary.message
        finally:
            ctrl.teardown()

    @pytest.mark.parametrize("cmd", ["SCREENSHOT_DISABLED_MSG", "XPAHT_NOT_SUPPORTED_MSG"])
    def test_excluded_constants_remain_unknown_keywords(self, cmd):
        ctrl = LiveController(_project(self._API_ONLY))
        try:
            res = ctrl.run_keyword(cmd)
            assert res.status != live_mod.ActionStatus.PASS
            assert "Unknown keyword" in res.message
            assert "needs an enabled driver" not in res.message
        finally:
            ctrl.teardown()

    def test_no_driver_switch_device_and_tui_gates(self, monkeypatch):
        from optics_framework.helper import live_tui

        ctrl = LiveController(
            _project(
                self._API_ONLY.rstrip()
                + "\n    llm_models:\n      - openai: {enabled: true}\n"
            )
        )
        try:
            with pytest.raises(OpticsError) as exc:
                ctrl.switch_device("emulator-5554")
            assert exc.value.code == Code.E0501
            assert "this session uses no-driver." in exc.value.message

            tui = live_tui.LiveTUI(ctrl)
            monkeypatch.setattr(live_tui, "get_app", lambda: SimpleNamespace(invalidate=lambda: None))
            ran_keywords = []
            monkeypatch.setattr(ctrl, "run_keyword", lambda raw: ran_keywords.append(raw))

            def _run_with_inputs(pre_run=None):
                if pre_run is not None:
                    pre_run()
                ctrl_n = [
                    b
                    for b in tui.app.key_bindings.get_bindings_for_keys((Keys.ControlN,))
                    if b.filter()
                ][-1]
                ctrl_n.handler(SimpleNamespace())
                tui.input_buffer.text = "/device"
                enter = [
                    b
                    for b in tui.app.key_bindings.get_bindings_for_keys((Keys.Enter,))
                    if b.filter()
                ][-1]
                enter.handler(SimpleNamespace())

            monkeypatch.setattr(tui.app, "run", _run_with_inputs)
            tui.run()

            assert ran_keywords == []
            status_text = "".join(text for _, text in tui._render_status())
            assert "no-driver" in status_text
            assert "Ctrl-N AI mode" not in status_text
            messages = [entry.message or entry.raw for entry in tui.entries]
            assert any("needs an enabled driver" in msg for msg in messages)
            assert not any("No LLM engine is enabled" in msg for msg in messages)
            assert any("this session uses no-driver." in msg for msg in messages)
        finally:
            ctrl.teardown()

    def test_build_keywords_derives_driverless_and_excludes_future_non_driver_sources(self, monkeypatch):
        from optics_framework.api import keywords as keywords_mod

        class _FutureDatabase:
            def run_query(self, sql: str) -> str:
                return sql

        monkeypatch.setattr(keywords_mod, "KEYWORD_SOURCES", (*keywords_mod.KEYWORD_SOURCES, _FutureDatabase))
        assert "run_query" not in keywords_mod.device_keyword_names()
        assert "press_element" in keywords_mod.device_keyword_names()

        ctrl = LiveController(_project(self._API_ONLY))
        try:
            built = keywords_mod.build_keywords(ctrl.session)
            assert built.action_keyword is None
            assert "invoke_api" in built.keyword_map
            assert "press_element" not in built.keyword_map
        finally:
            ctrl.teardown()


def _shell(driver: str, caps: dict) -> LiveController:
    """A LiveController shell with just enough state for the driver-type helpers."""
    ctrl = LiveController.__new__(LiveController)
    ctrl.config = Config(
        driver_sources=[{driver: DependencyConfig(enabled=True, capabilities=caps)}]
    )
    ctrl.driver_type = ctrl._enabled_driver_name()
    # Mirror the constructor: the target label is computed once at init.
    ctrl.active_target_label = ctrl._get_target_id_from_config()
    return ctrl


class TestDeviceSwitching:
    def test_switch_device_raises_for_non_switchable(self):
        c = _shell("playwright", {"browser": "chromium"})
        with pytest.raises(OpticsError) as exc:
            c.switch_device("anything")
        assert exc.value.code == Code.E0501
        assert "Appium sessions only" in exc.value.message


class _Proc:
    def __init__(self, stdout: str):
        self.stdout = stdout


_ADB_OUT = (
    "List of devices attached\n"
    "emulator-5554\tdevice\n"
    "ABCD1234\tdevice\n"
    "offlinedev\toffline\n"   # not ready -> excluded
    "\n"
)
# idevice_id -l prints one UDID per line; tolerate an optional (USB)/(Network) suffix.
_IDEVICE_OUT = (
    "00008030-001A2D3E1234567A\n"
    "00008101-AABBCCDDEEFF0011 (USB)\n"
    "\n"
)


def _fake_run(adb_out="", ios_out="", missing=()):
    def _run(cmd, **kwargs):
        tool = cmd[0]
        if tool in missing:
            raise FileNotFoundError(tool)
        if cmd[:2] == ["adb", "devices"]:
            return _Proc(adb_out)
        if tool == "idevice_id":
            return _Proc(ios_out)
        return _Proc("")
    return _run


class TestDeviceListing:
    def test_list_android_devices(self, monkeypatch):
        monkeypatch.setattr(live_mod.subprocess, "run", _fake_run(adb_out=_ADB_OUT))
        assert LiveController.list_android_devices() == ["emulator-5554", "ABCD1234"]

    def test_missing_tools_degrade_gracefully(self, monkeypatch):
        monkeypatch.setattr(
            live_mod.subprocess, "run", _fake_run(missing=("adb", "idevice_id"))
        )
        assert LiveController.list_android_devices() == []
        assert LiveController.list_ios_devices() == []
        assert LiveController.list_devices() == []

    def test_only_ios_present(self, monkeypatch):
        # adb returns nothing, idevice_id has devices -> /device still shows the iOS ones.
        monkeypatch.setattr(live_mod.subprocess, "run", _fake_run(ios_out=_IDEVICE_OUT))
        assert LiveController.list_devices() == [
            ("00008030-001A2D3E1234567A", "ios"),
            ("00008101-AABBCCDDEEFF0011", "ios"),
        ]


class _FakeManager:
    def terminate_session(self, _session_id):
        return None


def _teardown_shell(artifacts_dir: str) -> LiveController:
    """A LiveController shell wired just enough to exercise teardown()."""
    ctrl = LiveController.__new__(LiveController)
    ctrl._artifacts_dir = artifacts_dir
    ctrl.session_id = "sid"
    ctrl.manager = _FakeManager()
    ctrl._live_log_handler = None  # makes _teardown_live_logging a no-op
    return ctrl


class TestArtifactsPersistence:
    def test_teardown_removes_empty_dir(self):
        d = tempfile.mkdtemp(prefix="optics_live_shots_")
        _teardown_shell(d).teardown()
        # An empty session dir is cleaned up so it doesn't litter.
        assert not os.path.isdir(d)
