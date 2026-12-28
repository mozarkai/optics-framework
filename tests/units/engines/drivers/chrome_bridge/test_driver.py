"""The chrome driver against a real broker and fake extension hosts: connecting, profile choice, tab locks and errors."""
from __future__ import annotations

import io
import subprocess  # nosec B404
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.processes import pid_alive
from optics_framework.engines.drivers.chrome import Chrome
from optics_framework.engines.drivers.chrome_bridge.client import BridgeError
from optics_framework.engines.drivers.chrome_bridge.locator import ChromeElement, parse_locator
from optics_framework.helper.execute import run_project
from optics_framework.optics import Optics

from .conftest import EXTENSION_ENTRY, REAL_POPEN, FakeError, FakeExtensionHost, kill_pid, seed_profiles, wait_until

TAB = {"tab": {"id": 7, "title": "Inbox", "url": "https://mail.test/"}}
ATTACH = {"tab": "active", "auto_setup": False, "auto_launch": False, "settle_timeout_ms": 0}
HOLDER = (
    "import os\n"
    "import sys\n"
    "from optics_framework.engines.drivers.chrome import Chrome\n"
    f"driver = Chrome({{'capabilities': {ATTACH!r}}})\n"
    "driver.launch_app()\n"
    "print('ready', os.getpid(), flush=True)\n"
    "sys.stdin.read()\n"
)


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def tab_handler(method: str, params: dict[str, Any]) -> Any:
    return TAB if method == "tabs.active" else {}


def test_tab_lock_contention_and_dead_owner(broker, client):
    with FakeExtensionHost(label="Work", handler=tab_handler):
        holder = REAL_POPEN([sys.executable, "-c", HOLDER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        owner = None
        try:
            started = holder.stdout.readline().split()
            assert started[:1] == ["ready"], started
            owner = int(started[1])
            contender = Chrome({"capabilities": ATTACH})
            with pytest.raises(OpticsError, match=rf"in use by another Optics run \(pid {owner}\)") as locked:
                contender.launch_app()
            assert locked.value.code == Code.E0401
            assert "lock-" not in locked.value.message
            # Another run can neither take the tab nor reset, read or mutate its capture or holds, even with a string or omitted tabId.
            refused = []
            for method in ("tabs.disown", "network.arm", "network.take", "network.body", "cdp.hold", "cdp.release"):
                with pytest.raises(BridgeError) as taken:
                    client.request(method, {"tabId": TAB["tab"]["id"]})
                refused.append(taken.value.code)
            assert refused == ["locked"] * 6
            string_tab_id = str(TAB["tab"]["id"])
            with pytest.raises(BridgeError) as string_id:
                client.request("network.take", {"tabId": string_tab_id})
            assert string_id.value.code == "bad_request"
            with pytest.raises(BridgeError) as missing_id:
                client.request("cdp.hold", {"key": "network", "commands": []})
            assert missing_id.value.code == "locked"
        finally:
            if owner:
                kill_pid(owner)
            holder.kill()
            holder.wait(timeout=5.0)
            holder.stdin.close()
            holder.stdout.close()
        wait_until(lambda: not pid_alive(owner), what="the lock's owner to end")
        successor = Chrome({"capabilities": ATTACH})
        assert successor.launch_app() is not None
        successor.terminate()


@pytest.mark.parametrize("takes", [
    lambda client: client.acquire_lock(TAB["tab"]["id"], target=None),
    lambda client: client.request("cdp.hold", {"tabId": TAB["tab"]["id"]}, timeout_s=10.0),
    lambda client: client.request("cdp.hold", {}, timeout_s=10.0),
], ids=["a run", "a call with no lock", "a call on the tab in front"])
def test_the_tab_of_a_killed_run_is_taken_only_once_it_is_handed_back(broker, client, takes):
    """The hand-back is cut off by a browser that quits, then not finished in time, then done. The default profile
    changes meanwhile, which must not send the waiting call to another profile."""
    asked, answer = threading.Semaphore(0), threading.Event()
    late = iter([FakeError("timeout", "tabs.disown did not finish within 30000 ms")])

    def quits(method: str, params: dict[str, Any]) -> Any:
        if method == "tabs.disown":
            away.hang_up()
            asked.release()
        return tab_handler(method, params)

    def finishes_late(method: str, params: dict[str, Any]) -> Any:
        if method == "tabs.disown":
            asked.release()
            if (error := next(late, None)) is not None:
                raise error
            answer.wait(20.0)
        return tab_handler(method, params)

    with FakeExtensionHost("inst-work", handler=quits) as away:
        client.set_default("inst-work")
        holder = REAL_POPEN([sys.executable, "-c", HOLDER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        with holder:
            kill_pid(int(holder.stdout.readline().split()[1]))
            # nothing has reaped the killed run yet, as in a container with no init
            assert asked.acquire(timeout=15.0), "the broker never asked for the tab back"
            holder.kill()
    with (
        ThreadPoolExecutor(1) as pool,
        FakeExtensionHost("inst-home", handler=tab_handler) as home,
        FakeExtensionHost("inst-work", handler=finishes_late, at_once=True),
    ):
        for _ in range(2):
            assert asked.acquire(timeout=15.0), "the broker did not ask again"
        taken = pool.submit(takes, client)
        with pytest.raises(TimeoutError):
            taken.result(timeout=1.0)
        client.set_default("inst-home")
        answer.set()
        assert taken.result(timeout=10.0) is not None
        assert home.received == []
        assert client.acquire_lock(TAB["tab"]["id"], target="inst-home"), "the waiting call took the tab of another profile"


@pytest.mark.parametrize("pid", [0, 2**40])
def test_a_lock_for_what_is_no_process_id_is_refused(broker, client, pid):
    with FakeExtensionHost("inst-work", handler=tab_handler):
        with pytest.raises(BridgeError) as refused:
            client.request("locks.acquire", {"tabId": TAB["tab"]["id"], "ownerPid": pid}, timeout_s=5.0)
    assert refused.value.code == "bad_request"


@pytest.mark.parametrize(("wire_code", "optics_code"), [
    ("element_gone", Code.E0201),
    ("not_found", Code.E0201),
    ("covered", Code.E0201),
    ("not_actionable", Code.E0401),
    ("dialog_open", Code.E0401),
    ("not_scriptable", Code.E0401),
    ("origin_blocked", Code.E0401),
    ("script_error", Code.E0401),
    ("timeout", Code.E0401),
    ("message_too_large", Code.E0401),
    ("bad_params", Code.E0401),
    ("internal", Code.E0401),
    ("no_file_chooser", Code.E0405),
    ("one_file_field", Code.E0405),
    ("not_connected", Code.E0106),
    ("no_tab", Code.E0106),
    ("version_skew", Code.E0106),
    ("unauthorized", Code.E0106),
    ("duplicate_instance", Code.E0106),
    ("control_disabled", Code.E0106),
    ("ambiguous_target", Code.E0501),
])
def test_bridge_errors_map_to_optics_codes(broker, wire_code, optics_code):
    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "page.click":
            raise FakeError(wire_code, f"extension says {wire_code}-detail")
        return tab_handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": {**ATTACH, "connect_timeout_ms": 500}})
        driver.launch_app()
        button = ChromeElement.from_bridge({"ref": "r1", "selector": "#go"})
        with pytest.raises(OpticsError) as failed:
            driver.press_element(button)
        driver.terminate()
    assert failed.value.code == optics_code
    assert f"{wire_code}-detail" not in failed.value.message


@pytest.mark.parametrize("interactive", [False, True])
def test_profile_selector_never_drives_another_profile(monkeypatch, broker, fake_chrome, launches, interactive):
    seed_profiles(fake_chrome, {"Default": ("Personal", "p@example.test", EXTENSION_ENTRY), "Profile 1": ("Work", "w@example.test", EXTENSION_ENTRY)})
    if interactive:
        monkeypatch.delenv("OPTICS_NON_INTERACTIVE")
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setattr(sys, "stdin", _Terminal())
        monkeypatch.setattr(sys, "stdout", _Terminal())
    caps = {"browser": "chrome", "profile": "Work", "connect_timeout_ms": 1000, "auto_setup": interactive}
    driver = Chrome({"capabilities": caps})
    with FakeExtensionHost("personal-0001", label="Personal", profile_email="p@example.test"):
        with pytest.raises(OpticsError, match="Work") as missing:
            driver.connect()
    assert missing.value.code == Code.E0102
    assert any("--profile-directory=Profile 1" in argv for argv in launches.browsers), launches.browsers


def test_paused_profile_refused_at_connect(broker):
    with FakeExtensionHost(label="Work", control_enabled=False):
        driver = Chrome({"capabilities": {"profile": "Work", "auto_setup": False, "auto_launch": False}})
        with pytest.raises(OpticsError, match="Allow Optics") as paused:
            driver.connect()
    assert paused.value.code == Code.E0102


@pytest.mark.parametrize("origins", [[], ["ftp://example.test"], ["https://example.test/path"], ["not-a-url"]])
def test_invalid_allowed_origins_refused(origins):
    with pytest.raises(OpticsError, match="allowed_origins") as invalid:
        Chrome({"capabilities": {"allowed_origins": origins}})
    assert invalid.value.code == Code.E0501


def test_disallowed_origin_refused_before_launch(broker):
    with FakeExtensionHost(label="Work", handler=tab_handler) as host:
        driver = Chrome({"capabilities": {**ATTACH, "allowed_origins": ["https://app.example.test"]}})
        with pytest.raises(OpticsError, match="allowed_origins") as blocked:
            driver.launch_app("https://other.example.test/page")
    assert blocked.value.code == Code.E0401
    assert host.received == []


def test_auto_launch_opens_the_profile_with_the_extension(broker, fake_chrome, launches):
    seed_profiles(fake_chrome, {"Default": ("Personal", "", None), "Profile 1": ("Work", "", EXTENSION_ENTRY)})
    driver = Chrome({"capabilities": {"connect_timeout_ms": 1000, "auto_setup": False}})
    with pytest.raises(OpticsError, match="optics chrome setup") as never_connected:
        driver.connect()
    assert never_connected.value.code == Code.E0102
    assert len(launches.browsers) == 1, launches.browsers
    assert "--profile-directory=Profile 1" in launches.browsers[0]
    assert "--restore-last-session" in launches.browsers[0]


@pytest.mark.parametrize("non_interactive", ["OPTICS_NON_INTERACTIVE", "CI"])
def test_non_interactive_connect_fails_fast_naming_connected_browsers(monkeypatch, broker, non_interactive):
    monkeypatch.delenv("OPTICS_NON_INTERACTIVE")
    monkeypatch.setenv(non_interactive, "1")
    with FakeExtensionHost(label="Personal"):
        driver = Chrome({"capabilities": {"browser": "msedge", "auto_setup": False, "auto_launch": False}})
        with pytest.raises(OpticsError, match=r"Google Chrome \(Personal\).*optics chrome setup") as not_connected:
            driver.connect()
    assert not_connected.value.code == Code.E0102


def test_non_interactive_run_without_extension_installs_nothing(broker, bridge_env, fake_chrome, launches):
    seed_profiles(fake_chrome, {"Default": ("Personal", "", None)})
    driver = Chrome({"capabilities": {"connect_timeout_ms": 500}})
    with pytest.raises(OpticsError, match="optics chrome setup") as not_connected:
        driver.connect()
    assert not_connected.value.code == Code.E0102
    assert not bridge_env.host_dir.exists(), "a CI run registered native hosts for a browser without the extension"
    assert launches.browsers == []


def test_failed_connect_not_retried_for_artifacts(broker, tmp_path, fake_chrome, launches):
    seed_profiles(fake_chrome, {"Default": ("Personal", "", EXTENSION_ENTRY)})
    project = tmp_path / "project"
    (project / "test_cases").mkdir(parents=True)
    (project / "modules").mkdir()
    (project / "config.yaml").write_text(
        "driver_sources:\n  - chrome:\n      enabled: true\n      capabilities:\n        connect_timeout_ms: 500\n        auto_setup: false\n"
        "elements_sources:\n  - chrome_screen:\n      enabled: true\n",
        encoding="utf-8",
    )
    (project / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1\nOpen Site,Launch App,https://example.test/\nOpen Site,Press Element,css=#go\n",
        encoding="utf-8",
    )
    (project / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign In,Open Site\n", encoding="utf-8")
    assert run_project(str(project), use_printer=False) is False
    assert len(launches.browsers) == 1, f"{len(launches.browsers)} browser launches for one failed connect"


@pytest.mark.parametrize(("keycode", "pressed"), [
    ("ctrl+a", {"key": "a", "modifierKeys": ["Control"]}),
    ("ctrl + a", {"key": "a", "modifierKeys": ["Control"]}),
    ("<enter>", {"key": "Enter"}),
    ("<A>", {"key": "A"}),
    ("KEYCODE_ENTER", {"key": "Enter"}),
    ("esc", {"key": "Escape"}),
    ("page_down", {"key": "PageDown"}),
    ("Entr", Code.E0403),
    ("shift+Entr", Code.E0403),
    ("printscreen", Code.E0105),
], ids=[
    "a chord", "a chord with spaces", "an angle-bracketed name", "an angle-bracketed character", "an Android keycode", "a synonym", "an underscored name",
    "a misspelt name", "a misspelt name in a chord", "a key Chrome cannot press",
])
def test_press_keycode_sends_a_key_the_page_sees_or_refuses_it(broker, keycode, pressed):
    with FakeExtensionHost(label="Work", handler=tab_handler) as host:
        driver = Chrome({"capabilities": ATTACH})
        driver.launch_app()
        if isinstance(pressed, Code):
            with pytest.raises(OpticsError) as refused:
                driver.press_keycode(keycode)
            assert refused.value.code == pressed
        else:
            driver.press_keycode(keycode)
        driver.terminate()
    sent = [{k: v for k, v in m["params"].items() if k in ("key", "modifierKeys")} for m in host.received if m["method"] == "cdp.key"]
    assert sent == ([] if isinstance(pressed, Code) else [pressed])


@pytest.mark.parametrize(("locator", "query"), [
    ("css=#login", {"kind": "css", "value": "#login", "exact": False, "visibleOnly": False}),
    ("CSS=#login", {"kind": "css", "value": "#login", "exact": False, "visibleOnly": False}),
    ("loc=css:.btn", {"kind": "css", "value": ".btn", "exact": False, "visibleOnly": False}),
    ("#Trending", {"kind": "css", "value": "#Trending", "orText": True, "exact": False, "visibleOnly": False}),
    ("div.card > a", {"kind": "css", "value": "div.card > a", "orText": True, "exact": False, "visibleOnly": False}),
    ("#91", {"kind": "auto", "value": "#91", "exact": False, "visibleOnly": False}),
    ("//button[@id='ok']", {"kind": "xpath", "value": "//button[@id='ok']", "exact": False, "visibleOnly": False}),
    ("xpath=//a", {"kind": "xpath", "value": "//a", "exact": False, "visibleOnly": False}),
    ("id=email", {"kind": "id", "value": "email", "exact": False, "visibleOnly": False}),
    ("testid=submit", {"kind": "testid", "value": "submit", "exact": False, "visibleOnly": False}),
    ("data-test=submit", {"kind": "testid", "value": "submit", "exact": False, "visibleOnly": False}),
    ("role=button[name='Save']", {"kind": "role", "value": "button[name='Save']", "exact": False, "visibleOnly": False}),
    ("loc=role:link", {"kind": "role", "value": "link", "exact": False, "visibleOnly": False}),
    ("loc=href:/docs", {"kind": "href", "value": "/docs", "exact": False, "visibleOnly": False}),
    ('text="Exact"', {"kind": "text", "value": "Exact", "exact": True, "visibleOnly": False}),
    ("text=Sign in", {"kind": "text", "value": "Sign in", "exact": False, "visibleOnly": False}),
    ("label=Email", {"kind": "label", "value": "Email", "exact": False, "visibleOnly": False}),
    ("placeholder=Search", {"kind": "placeholder", "value": "Search", "exact": False, "visibleOnly": False}),
    ("Sign in", {"kind": "auto", "value": "Sign in", "exact": False, "visibleOnly": False}),
    ('"Sign in"', {"kind": "auto", "value": "Sign in", "exact": True, "visibleOnly": False}),
])
def test_locator_spellings_map_to_extension_queries(locator, query):
    assert parse_locator(locator) == query


def test_zero_size_element_has_no_box():
    assert ChromeElement.from_bridge({"ref": "r1", "rect": {"x": 5, "y": 5, "width": 0, "height": 20}}).bbox() is None


def test_get_logs_reads_the_console_of_the_tab_it_drives(broker, tmp_path):
    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "page.logs":
            entries = [] if params.get("sinceSeq") is None else [{"source": "console", "level": "error", "message": "checkout failed"}]
            return {"entries": entries, "nextSeq": 1}
        return tab_handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        optics = Optics()
        optics.setup(config={
            "driver_sources": [{"chrome": {"enabled": True, "capabilities": ATTACH}}],
            "elements_sources": [{"chrome_screen": {"enabled": True}}],
            "execution_output_path": str(tmp_path),
        })
        try:
            optics.launch_app()
            logs = optics.get_logs(level="all")
        finally:
            optics.quit()
    assert [(r["level"], r["message"]) for r in logs] == [("error", "checkout failed")]
