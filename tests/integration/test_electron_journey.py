"""An Electron app that the Playwright driver starts: its windows, its main process and its cleanup."""

import pathlib
import subprocess  # nosec
import sys
from xml.etree import ElementTree

import pytest

playwright_api = pytest.importorskip("playwright.async_api")
pytest.importorskip("websockets")

from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "electron_fixture"

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        app: {app}
        element_timeout_ms: 5000{env}
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Notes
Notes,Journey
Suite Teardown,Close Notes
"""


@pytest.fixture(scope="module", autouse=True)
def _require_electron():
    if not (FIXTURE / "node_modules" / "electron" / "path.txt").is_file():
        pytest.skip(f"Electron is not installed: npm ci --prefix {FIXTURE}")


def _running_fixture() -> list[str]:
    if sys.platform == "win32":
        return []
    listing = subprocess.run(["ps", "-A", "-o", "command="], capture_output=True, text=True, check=True).stdout  # nosec
    return [line for line in listing.splitlines() if str(FIXTURE) in line]


READ_THEME = (
    '"return JSON.parse(require(\'fs\').readFileSync(require(\'path\').join('
    'electron.app.getPath(\'userData\'), \'store.json\'), \'utf8\')).settings.theme"'
)
JOURNEY = [
    "Assert Presence,No notes",
    "Press Element,New note",
    "Enter Text,css=#title,Packing list",
    "Enter Text,css=#body,Passport and charger",
    "Select Dropdown Option,css=#tag,Travel",
    "Upload File,Attach files,notes.txt|photo.txt",
    'Assert Presence,"Attached: notes.txt, photo.txt"',
    "Press Element,Save",
    "Assert Presence,Packing list · Travel",
    "Press Element,New note",
    "Enter Text,css=#title,Flight times",
    "Select Dropdown Option,css=#tag,Work",
    "Press Element,css=#archived",
    "Press Element,Save",
    "Enter Text,Search notes,pack",
    "Is Element,Packing list · Travel,visible,5",
    "Clear Element Text,Search notes",
    "Press Element,Archived",
    "Assert Presence,Flight times · Work",
    "Press Element,Active",
    "Press Element,Packing list · Travel",
    "Press Element,Delete",
    "Assert Presence,Kept",
    "Get Dialog Message,store_as=message",
    'Assert Equality,${message},"Delete ""Packing list""?"',
    "Press Element,Open in window",
    "Switch Window,Note: Packing",
    "Assert Presence,Passport and charger",
    "Close Window",
    "Execute Main Script,electron.Menu.getApplicationMenu().getMenuItemById('open-settings').click()",
    "Switch Window,Settings",
    "Press Element,Dark",
    "Press Element,Ask before delete",
    "Press Element,Apply",
    "Assert Presence,Theme: dark",
    f"Execute Main Script,{READ_THEME},store_as=theme",
    "Assert Equality,${theme},dark",
    "Press Element,Delete",
    "Assert Presence,Deleted",
    "Press Element,Export CSV",
    "Wait For Download,field-notes,10",
]


def _project(tmp_path, journey, app=FIXTURE, env="") -> str:
    modules = [
        "module_name,module_step,param_1,param_2",
        "Open Notes,Launch App",
        *(f"Journey,{step}" for step in journey),
        "Close Notes,Close And Terminate App",
    ]
    files = {
        "config.yaml": CONFIG.format(app=app, env=env),
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


def test_a_journey_drives_the_windows_and_main_process_and_leaves_nothing_running(tmp_path):
    for name in ("notes.txt", "photo.txt"):
        (tmp_path / name).write_text(name, encoding="utf-8")

    assert run_project(_project(tmp_path, JOURNEY), use_printer=False) is True
    exported = (tmp_path / "execution_output" / "downloads" / "field-notes.csv").read_text()
    assert exported == "title,tag,archived\nFlight times,Work,true\n"
    assert _running_fixture() == []


def test_electron_main_script_advances_response_freshness(tmp_path, mock_api_server):
    sdk = Optics()
    sdk.setup(config=CONFIG.format(app=FIXTURE, env=""), execution_output_path_param=str(tmp_path))
    try:
        sdk.launch_app(mock_api_server)
        sdk.execute_script("fetch('/openapi.json?old').then(r => r.text())")
        sdk.execute_main_script(
            """electron.BrowserWindow.getFocusedWindow().webContents.executeJavaScript("fetch('/openapi.json?new').then(r => r.text())")"""
        )
        assert sdk.wait_for_response("/openapi.json")["url"].endswith("?new")
    finally:
        sdk.quit()


def test_get_logs_reads_electron_main_output_alongside_renderer_logs(tmp_path):
    sdk = Optics()
    sdk.setup(config=CONFIG.format(app=FIXTURE, env=""), execution_output_path_param=str(tmp_path))
    try:
        sdk.launch_app()
        sdk.execute_main_script("console.log('main stdout message'); console.error('main stderr message');")
        sdk.execute_script("console.log('renderer message')")
        logs = sdk.get_logs(since_last_call=True)
        observed = {(row["source"], row["message"]) for row in logs}
        assert {
            ("main", "main stdout message"),
            ("main", "main stderr message"),
            ("console", "renderer message"),
        } <= observed
        assert not any("ws://127.0.0.1" in line for _, line in observed)
        assert not any(
            line.startswith(("For help, see:", "Debugger attached.", "Waiting for the debugger to disconnect..."))
            for _, line in observed
        )
        assert sdk.get_logs(since_last_call=True, contains="message") == []

        sdk.execute_main_script("console.log('next main message')")
        new_logs = sdk.get_logs(since_last_call=True, contains="next main")
        assert [(row["source"], row["message"]) for row in new_logs] == [("main", "next main message")]

        sdk.execute_main_script("process.stdout.write('final main message')")
        sdk.close_and_terminate_app()
        final_logs = sdk.get_logs(since_last_call=True, contains="final main")
        assert [(row["source"], row["message"]) for row in final_logs] == [("main", "final main message")]
    finally:
        sdk.quit()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux can lack a display for a window")
@pytest.mark.parametrize(("app", "env", "says"), [
    pytest.param(FIXTURE, "", "Run under a virtual display: put xvfb-run -a in front", id="the-app-says-no-display"),
    pytest.param(FIXTURE, "\n        env:\n          DISPLAY: ':4999'", "capabilities.env sets DISPLAY=:4999",
                 id="the-app-env-pins-a-display"),
    pytest.param(FIXTURE, "\n        args: [--ozone-platform=wayland]", "capabilities.args has --ozone-platform=wayland",
                 id="the-app-is-forced-onto-wayland"),
    pytest.param("exits", "", None, id="the-app-fails-for-another-reason"),
    # an app that reports no display but keeps running fails at the DevTools deadline, with the same fix
    pytest.param("stays", "\n        connect_timeout_ms: 2000", "Run under a virtual display: put xvfb-run -a in front",
                 id="the-app-says-no-display-and-hangs"),
    # the error shows only the log's tail, but the display message before it still counts
    pytest.param("says-more", "", "Run under a virtual display: put xvfb-run -a in front",
                 id="the-app-says-no-display-then-writes-a-long-log"),
])
def test_an_app_with_no_display_says_to_run_under_a_virtual_one(tmp_path, monkeypatch, app, env, says):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    if app in ("exits", "stays", "says-more"):
        script = {
            "exits": "echo 'Error: Cannot find module main.js' >&2\nexit 3",
            "stays": "echo 'ERROR:ozone_platform_x11.cc Missing X server or $DISPLAY' >&2\nexec sleep 30",
            "says-more": "echo 'ERROR:ozone_platform_x11.cc Missing X server or $DISPLAY' >&2\n"
                         "for i in $(seq 100); do echo \"shutting down part $i of the app, cleanly\"; done\nexit 1",
        }[app]
        app = tmp_path / "broken-app"
        app.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        app.chmod(0o755)

    assert run_project(_project(tmp_path, ["Assert Presence,No notes"], app=app, env=env), use_printer=False) is False
    case = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase[@name='Suite Setup']")
    setup = next(child for child in case if child.tag in ("failure", "error"))
    assert setup.get("code") == "E0102"
    if says:
        assert says in setup.text
        assert "headless" not in setup.text
    else:
        assert "has no display" not in setup.text
        assert "xvfb-run" not in setup.text
    assert _running_fixture() == []


# Once the app reports its DevTools endpoint it has a window to show, so a later failure is not about the display.
@pytest.mark.parametrize(("owner", "method"), [
    pytest.param(playwright_api.BrowserType, "connect_over_cdp", id="optics-fails-to-connect"),
    pytest.param(playwright_api.BrowserContext, "wait_for_event", id="the-first-window-never-comes"),
])
def test_a_failure_after_the_app_starts_gets_no_display_advice(tmp_path, monkeypatch, owner, method):
    async def fails(self, *args, **options):
        raise playwright_api.Error(f"{method}: Target closed. Browser logs: Missing X server or $DISPLAY")

    monkeypatch.setattr(owner, method, fails)
    if method == "wait_for_event":
        # The app has opened its window by the time Optics looks: take it away, so Optics waits for the first one.
        monkeypatch.setattr(playwright_api.BrowserContext, "pages", property(lambda self: []))

    assert run_project(_project(tmp_path, ["Assert Presence,No notes"]), use_printer=False) is False
    case = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase[@name='Suite Setup']")
    setup = next(child for child in case if child.tag in ("failure", "error"))
    assert setup.get("code") == "E0102"
    assert "has no display" not in setup.text
    assert f"{method}: Target closed" in setup.text
    assert _running_fixture() == []
