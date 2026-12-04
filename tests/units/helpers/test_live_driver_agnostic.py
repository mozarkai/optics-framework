import contextlib
import http.server
import io
import os
import tempfile
import textwrap
import threading
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.plain_text import PlainTextOutput

from optics_framework.common.config_handler import Config, DependencyConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import live as live_mod
from optics_framework.helper.live import LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


@contextlib.contextmanager
def _ping_server(monkeypatch):
    """Run a local HTTP server responding 200 JSON on GET /ping."""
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
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _write_ping_api(project_dir: str, port: int) -> None:
    with open(os.path.join(project_dir, "api.yaml"), "w", encoding="utf-8") as fh:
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


    @pytest.mark.parametrize(("extra", "expected"), [("", True), ("ocr_while_waiting: false\n", False)], ids=["omitted", "off"])
    def test_ocr_while_waiting_in_config_yaml_reaches_the_live_session(self, extra, expected):
        assert live_mod._compose_config(_project(_PLAYWRIGHT + extra)).ocr_while_waiting is expected


class TestConfigErrorSurfacing:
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

    def test_optics_live_names_the_device_whose_stack_it_cannot_drive(self, capsys):
        d = _project("""
elements_sources:
  - playwright_find_element: {enabled: true}
devices:
  PH1:
    driver_sources:
      - playwright: {enabled: true}
  PH2:
    driver_sources:
      - playwright: {enabled: true}
      - selenium: {enabled: true}
""")
        with pytest.raises(SystemExit):
            live_mod.live_main(d)
        assert "Device PH2: optics live supports exactly one enabled driver; found: playwright, selenium." in " ".join(capsys.readouterr().err.split())


class TestApiOnlyLiveMode:
    _API_ONLY = """
    driver_sources:
      - playwright: {enabled: false}
    elements_sources:
      - playwright_find_element: {enabled: false}
    """

    def test_api_only_live_session_runs_flow_and_api_keywords(self, monkeypatch):
        with _ping_server(monkeypatch) as port:
            project_dir = _project(self._API_ONLY)
            _write_ping_api(project_dir, port)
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
                assert ctrl.has_driver is False
                assert ctrl.active_target() == "no-driver"
                names = ctrl.keyword_names()
                assert "invoke_api" in names
                assert "evaluate" in names
                assert "condition" in names
                assert "sleep" in names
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

            with pytest.raises(OpticsError) as png_exc:
                ctrl.screenshot_png_bytes()
            assert png_exc.value.code == Code.E0501
            assert "needs an enabled driver" in png_exc.value.message

            summary = ctrl.run_natural_language("tap login", lambda _step: None)
            assert summary.status == live_mod.NLRunStatus.FAIL
            assert "needs an enabled driver" in summary.message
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

            ran_keywords = []
            monkeypatch.setattr(ctrl, "run_keyword", lambda raw: ran_keywords.append(raw))

            buf = io.StringIO()
            with create_pipe_input() as pipe_input:
                with create_app_session(input=pipe_input, output=PlainTextOutput(buf)):
                    tui = live_tui.LiveTUI(ctrl)
                    pipe_input.send_text("\x0e/device\r/quit\r")
                    tui.run()

            rendered = buf.getvalue()
            assert ran_keywords == []
            assert "no-driver" in rendered
            assert "Ctrl-N AI mode" not in rendered
            messages = [entry.message or entry.raw for entry in tui.entries]
            assert any("needs an enabled driver" in msg for msg in messages)
            assert not any("No LLM engine is enabled" in msg for msg in messages)
            assert any("this session uses no-driver." in msg for msg in messages)
        finally:
            ctrl.teardown()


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

    def test_switch_device_preserves_session_apis(self, monkeypatch):
        from optics_framework.common.factories import DeviceFactory, ElementSourceFactory
        from optics_framework.common.instance_fallback import InstanceFallback

        with _ping_server(monkeypatch) as port:
            project_dir = _project(
                """
                driver_sources:
                  - appium:
                      enabled: true
                      url: http://127.0.0.1:4723
                      capabilities:
                        platformName: Android
                elements_sources:
                  - appium_find_element:
                      enabled: true
                """
            )
            _write_ping_api(project_dir, port)
            fake_driver = SimpleNamespace(
                terminate=lambda: None,
                attach_screen=lambda _read: None,
                pixel_ratio=1.0,
            )
            monkeypatch.setattr(DeviceFactory, "get_driver", lambda *_args, **_kwargs: InstanceFallback([fake_driver]))
            monkeypatch.setattr(ElementSourceFactory, "get_driver", lambda *_args, **_kwargs: InstanceFallback([]))

            ctrl = LiveController(project_dir)
            try:
                ctrl.switch_device("emulator-5554")
                assert ctrl.active_target_label == "emulator-5554"
                result = ctrl.run_keyword("invoke_api health.ping")
                assert result.status == live_mod.ActionStatus.PASS
                assert result.value["body"] == {"ok": True}
            finally:
                ctrl.teardown()
