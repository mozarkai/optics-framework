"""An Electron app that the Playwright driver starts: its windows, its main process and its cleanup."""

import pathlib
import subprocess  # nosec
import sys

import pytest

pytest.importorskip("playwright.async_api")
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
        element_timeout_ms: 5000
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


def test_a_journey_drives_the_windows_and_main_process_and_leaves_nothing_running(tmp_path):
    for name in ("notes.txt", "photo.txt"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    modules = [
        "module_name,module_step,param_1,param_2",
        "Open Notes,Launch App",
        *(f"Journey,{step}" for step in JOURNEY),
        "Close Notes,Close And Terminate App",
    ]
    files = {
        "config.yaml": CONFIG.format(app=FIXTURE),
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    assert run_project(str(tmp_path), use_printer=False) is True
    exported = (tmp_path / "execution_output" / "downloads" / "field-notes.csv").read_text()
    assert exported == "title,tag,archived\nFlight times,Work,true\n"
    assert _running_fixture() == []


def test_electron_main_script_advances_response_freshness(tmp_path, mock_api_server):
    sdk = Optics()
    sdk.setup(config=CONFIG.format(app=FIXTURE), execution_output_path_param=str(tmp_path))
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
    sdk.setup(config=CONFIG.format(app=FIXTURE), execution_output_path_param=str(tmp_path))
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


def test_electron_main_log_reads_resume_after_budget_and_oversized_line(tmp_path, monkeypatch):
    from optics_framework.engines.drivers import electron_app

    monkeypatch.setattr(electron_app, "_MAX_LOG_LINE_BYTES", 16)
    monkeypatch.setattr(electron_app, "_LOG_READ_BYTES", 64)
    app = electron_app.ElectronApp(FIXTURE, [], {}, tmp_path / "user-data")
    try:
        app._log.write_bytes(b"first\n" + b"x" * 100 + b"\nlast")
        assert [row["message"] for row in app.read_main_logs()] == ["first"]
        assert list(app.read_main_logs()) == []
        with app._log.open("ab") as log:
            log.write(b" line\n")
        assert [row["message"] for row in app.read_main_logs()] == ["last line"]
        assert list(app.read_main_logs()) == []
    finally:
        app.stop()
