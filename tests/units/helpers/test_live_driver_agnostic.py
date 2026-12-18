import http.server
import os
import tempfile
import textwrap
import threading
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import live as live_mod
from optics_framework.helper.live import LiveController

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


    def test_a_refused_elements_file_fails_the_step_until_it_is_fixed(self):
        project = _project("driver_sources: []\nelements_sources: []\n")
        elements = os.path.join(project, "elements.yaml")
        with open(elements, "w", encoding="utf-8") as fh:
            fh.write("Elements:\n  - start: '1'\n  - start: '2'\n  - other: '5'\n")
        ctrl = LiveController(project)
        try:
            refused = ctrl.run_keyword("Evaluate ${total} ${other}+1")
            assert (refused.status, refused.recorded) == (live_mod.ActionStatus.FAIL, False)
            assert f"[E0501] {elements}: element 'start' is written twice" in refused.message

            with open(elements, "w", encoding="utf-8") as fh:
                fh.write("Elements:\n  - start: '1'\n  - other: '5'\n")
            fixed = ctrl.run_keyword("Evaluate ${total} ${other}+1")
            assert (fixed.status, fixed.value) == (live_mod.ActionStatus.PASS, 6)
        finally:
            ctrl.teardown()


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

                # Temporary until #1188 auto-loads project API files in optics live.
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
            ("press_element ${login}", "press_element"),
            ("launch_app", "launch_app"),
            ("validate_element", "validate_element"),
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


@pytest.mark.parametrize("platform", ["Android", "iOS", "Mac"])
def test_live_picker_lists_connected_phones_only_for_mobile_sessions(tmp_path, monkeypatch, platform):
    (tmp_path / "config.yaml").write_text(f"""
driver_sources:
  - appium:
      enabled: true
      capabilities: {{platformName: {platform}, deviceName: Pixel}}
elements_sources:
  - appium_find_element: {{enabled: true}}
""")
    controller = LiveController(str(tmp_path))
    listings = {
        ("adb", "devices"): "banner device\nList of devices attached\none\tdevice\ntwo\toffline\nthree\tunauthorized\n",
        ("idevice_id", "-l"): "phone (USB)\n",
    }
    try:
        with monkeypatch.context() as patch:
            patch.setattr("subprocess.run", lambda command, **kwargs: SimpleNamespace(stdout=listings[tuple(command)]))
            if platform == "Mac":
                assert controller.list_devices() == []
            else:
                assert controller.list_devices() == [("one", "android"), ("phone", "ios")]
                assert controller.list_devices("iOS") == [("phone", "ios")]
                del listings[("idevice_id", "-l")]
                assert controller.list_android_devices() == ["one"]
    finally:
        controller.teardown()


@pytest.mark.parametrize("fails", [False, True])
def test_live_can_discover_a_new_phone_during_a_switch_and_after_a_failed_rebuild(tmp_path, monkeypatch, fails):
    (tmp_path / "config.yaml").write_text("""
driver_sources:
  - appium: {enabled: true, capabilities: {platformName: Android, deviceName: Pixel}}
elements_sources:
  - appium_find_element: {enabled: true}
""")
    controller = LiveController(str(tmp_path))
    create = controller.manager.create_session
    polls = []

    def rebuild(*args, **kwargs):
        with monkeypatch.context() as patch:
            listing = "List of devices attached\nsecond device\nthird device\n"
            patch.setattr("subprocess.run", lambda command, **kwargs: SimpleNamespace(stdout=listing))
            polls.append(controller.list_android_devices())
        if fails:
            raise RuntimeError("server unavailable")
        return create(*args, **kwargs)

    try:
        monkeypatch.setattr(controller.manager, "create_session", rebuild)
        if fails:
            with pytest.raises(RuntimeError, match="server unavailable"):
                controller.switch_device("second")
        else:
            controller.switch_device("second")
        with monkeypatch.context() as patch:
            listing = "List of devices attached\nsecond device\n"
            patch.setattr("subprocess.run", lambda command, **kwargs: SimpleNamespace(stdout=listing))
            assert controller.list_devices("Android") == [("second", "android")]
            patch.setattr("subprocess.run", lambda command, **kwargs: SimpleNamespace(stdout="List of devices attached\n"))
            assert controller.list_android_devices() == []
        assert polls == [["second", "third"]]
    finally:
        controller.teardown()
