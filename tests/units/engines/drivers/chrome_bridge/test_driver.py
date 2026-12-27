"""The chrome driver against a real broker and fake extension hosts: connecting, profile choice, tab locks and errors."""
from __future__ import annotations

import io
import os
import subprocess  # nosec B404
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.processes import pid_alive
from optics_framework.engines.drivers import chrome, mac_front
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


def _write_watch_record(fd, record, offset):
    # The fake watcher reads synchronously, including on Windows where pwrite is unavailable.
    os.lseek(fd, offset, os.SEEK_SET)
    return os.write(fd, record)


def _updated_target(watch):
    if not watch.updates:
        return watch.target
    watch.updates.seek(0)
    _, generation, target = watch.updates.read(64).split()
    if watch.generation != int(generation):
        watch.target = int(target)
        watch.generation = int(generation)
    return watch.target


def _expire_watch(watches, front, visible_app):
    # A competing fallback could win the race and pick an unrelated visible window.
    assert len(watches) == 1
    watch = watches.pop()
    watch.returncode = 0
    return (_updated_target(watch) or visible_app) if front == watch.pid else front


def _simulate_watches(monkeypatch, watches, read_front):
    def give_back(pid, watch_s, to_pid=None, *, owner, updates=None):
        watch = SimpleNamespace(pid=pid, target=to_pid, generation=0, updates=updates, owner=owner, returncode=None)
        watch.poll = lambda: watch.returncode
        watches.append(watch)
        return watch

    def stop_watching(owner):
        watches[:] = [w for w in watches if w.owner is not owner]

    monkeypatch.setattr(chrome, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mac_front, "os", SimpleNamespace(pwrite=_write_watch_record))
    monkeypatch.setattr(mac_front, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mac_front, "WINDOW_WATCH_S", 60)  # Expire simulated processes explicitly.
    monkeypatch.setattr(mac_front, "front_pid", read_front)
    monkeypatch.setattr(mac_front, "give_front_back", give_back)
    monkeypatch.setattr(mac_front, "stop_giving_back", stop_watching)


@pytest.mark.parametrize("sample", [None, 101])
def test_popup_without_a_usable_click_sample_keeps_the_live_target(broker, monkeypatch, sample):
    browser, windowless_app, visible_app = 101, 202, 303
    watches = []
    front = windowless_app

    def handler(method, params):
        if method == "bridge.info":
            return {"background": True}
        if method == "cdp.click" and front != windowless_app:
            return {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
        return tab_handler(method, params)

    _simulate_watches(monkeypatch, watches, lambda: front)
    host = FakeExtensionHost(handler=handler)
    greeting = host.hello()
    monkeypatch.setattr(host, "hello", lambda: {**greeting, "browserPid": browser})
    with host:
        driver = Chrome({"capabilities": {**ATTACH, "background": True}})
        try:
            driver.launch_app()
            driver.press_coordinates(10, 20)
            front = sample
            driver.press_coordinates(20, 30)
            assert _expire_watch(watches, browser, visible_app) == windowless_app
        finally:
            driver.terminate()


@pytest.mark.parametrize("accepted", [True, False])
def test_popup_watch_checks_renewal_when_write_crosses_expiry(monkeypatch, accepted):
    watches = []
    _simulate_watches(monkeypatch, watches, lambda: 202)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(mac_front, "time", SimpleNamespace(monotonic=lambda: clock.now))
    watch = mac_front.PopupWatch()
    try:
        watch.extend(101, 202)
        first = watches[0]
        clock.now = 1

        def write_after_expiry(*args):
            clock.now = mac_front.WINDOW_WATCH_S
            if not accepted:
                first.returncode = 0
            size = _write_watch_record(*args)
            if accepted:
                _write_watch_record(args[0], args[1], 64)
            return size

        def read_ack(fd, size, offset):
            os.lseek(fd, offset, os.SEEK_SET)
            return os.read(fd, size)

        monkeypatch.setattr(mac_front.os, "pwrite", write_after_expiry)
        monkeypatch.setattr(mac_front.os, "pread", read_ack, raising=False)
        watch.extend(101, 303)
        assert first.updates.closed != accepted
        assert _expire_watch(watches, 101, 404) == (202 if accepted else 303)
    finally:
        watch.stop()


@pytest.mark.parametrize("sample", [None, 505])
def test_popup_watch_uses_fixed_window_on_short_write(monkeypatch, sample):
    watches = []
    _simulate_watches(monkeypatch, watches, lambda: 202)
    watch = mac_front.PopupWatch()
    try:
        watch.extend(101, 202)
        monkeypatch.setattr(mac_front.os, "pwrite", lambda *_: 0)
        watch.extend(101, 303)
        assert watches[0].updates is None
        if sample:
            watch.sample(sample)
            assert watches[0].target == sample
        watch.extend(101, None)
        assert _expire_watch(watches, 101, 404) == (sample or 303)
    finally:
        watch.stop()


@pytest.mark.parametrize("scenario", ["rollback", "renewal", "fixed", "expired", "no_report"])
def test_popup_watch_preserves_a_later_app_switch(monkeypatch, scenario):
    watches = []
    _simulate_watches(monkeypatch, watches, lambda: 202)
    watch = mac_front.PopupWatch()
    try:
        if scenario == "fixed":
            monkeypatch.setattr(mac_front.os, "pwrite", lambda *_: 0)
        watch.extend(101, 202)
        previous = watch.sample(303) if scenario == "rollback" else None
        child = watches[0]
        _updated_target(child)
        child.stdout = SimpleNamespace(fileno=lambda: 42, close=lambda: None)
        until = time.monotonic() + (-1 if scenario == "expired" else 10)
        report = f"{child.generation} 505 {until}".ljust(64).encode()
        reports = [] if scenario == "no_report" else [report]
        monkeypatch.setattr(mac_front, "select", SimpleNamespace(select=lambda *_: (reports, [], [])))
        monkeypatch.setattr(mac_front.os, "read", lambda *_: reports.pop(), raising=False)
        if scenario == "rollback":
            assert previous == 202
            watch.rollback(previous)
        else:
            monkeypatch.setattr(mac_front.os, "pwrite", lambda *_: 0)
            watch.extend(101, None)
        expected = {"expired": 404, "no_report": 202}.get(scenario, 505)
        assert _expire_watch(watches, 101, 404) == expected
    finally:
        watch.stop()


@pytest.mark.parametrize("scenario", ["retry", "slow_ownership"])
def test_popup_uses_only_a_current_delivered_sample(broker, monkeypatch, scenario):
    watches = []
    front = 202
    clock = SimpleNamespace(now=1)
    attempts = []

    def handler(method, params):
        nonlocal front
        if method == "bridge.info":
            return {"background": True}
        if method == "cdp.click":
            attempts.append(_updated_target(watches[0]))
            if front == 505:
                front = None
                raise FakeError("not_connected", "click not delivered")
        if method == "page.source":
            return {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
        if method == "tabs.own" and params["tabId"] == 8:
            clock.now += 61
        return tab_handler(method, params)

    _simulate_watches(monkeypatch, watches, lambda: front)
    monkeypatch.setattr(chrome, "time", SimpleNamespace(monotonic=lambda: clock.now))
    host = FakeExtensionHost(handler=handler)
    greeting = host.hello()
    monkeypatch.setattr(host, "hello", lambda: {**greeting, "browserPid": 101})
    with host:
        driver = Chrome({"capabilities": {**ATTACH, "background": True}})
        try:
            driver.launch_app()
            driver.press_coordinates(10, 20)
            if scenario == "retry":
                front = 505
                driver.press_coordinates(20, 30)
                assert attempts == [202, 505, 202]
                assert _expire_watch(watches, 101, 404) == 202
            else:
                driver.page_source()
                assert clock.now == 62
                assert _expire_watch(watches, 101, 404) == 404
        finally:
            driver.terminate()


def test_popup_watch_closes_updates_on_failed_launch(monkeypatch):
    def fail_launch(*args, updates, **kwargs):
        files.append(updates)

    files = []
    _simulate_watches(monkeypatch, [], lambda: 202)
    monkeypatch.setattr(mac_front, "give_front_back", fail_launch)
    mac_front.PopupWatch().extend(101, 202)
    assert files[0].closed


@pytest.mark.parametrize("refused", [False, True])
def test_pending_click_and_delayed_popup(broker, monkeypatch, refused):
    browser, windowless_app, visible_app = 101, 202, 303
    watches = []
    deadlines = []

    def deadline():
        updates = watches[0].updates
        updates.seek(0)
        return updates.read(64).split()[0]

    def handler(method, params):
        if method == "bridge.info":
            return {"background": True}
        if method == "cdp.click":
            deadlines.append(deadline())
            if refused:
                raise FakeError("locked", "busy")
        if method == "page.source":
            return {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
        return tab_handler(method, params)

    _simulate_watches(monkeypatch, watches, lambda: windowless_app)
    host = FakeExtensionHost(handler=handler)
    greeting = host.hello()
    monkeypatch.setattr(host, "hello", lambda: {**greeting, "browserPid": browser})
    with host:
        driver = Chrome({"capabilities": {**ATTACH, "background": True}})
        try:
            driver.launch_app()
            initial = deadline()
            if refused:
                with pytest.raises(OpticsError):
                    driver.press_coordinates(20, 30)
                assert _updated_target(watches[0]) in (None, 0)
            else:
                driver.press_coordinates(20, 30)
                driver.page_source()
                assert _expire_watch(watches, browser, visible_app) == windowless_app
            assert deadlines == [initial]
        finally:
            driver.terminate()


@pytest.mark.parametrize("expire_during_click", [False, True])
@pytest.mark.parametrize("method", ["page.click", "cdp.click", "page.locate"])
def test_background_popup_returns_focus_to_the_app_active_at_click(broker, monkeypatch, method, expire_during_click):
    browser, windowless_app, visible_app = 101, 202, 303
    front = visible_app

    def handler(name, params):
        nonlocal front
        if name == "bridge.info":
            return {"background": True}
        if name == method and params.get("tabId") == 7:
            on_delivery()
            front = browser
            return {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
        if name == "page.locate":
            # The lookup on the new tab outlasts the first watch.
            run_watches()
            return {"elements": [{"ref": "r1", "selector": "#go"}]}
        return tab_handler(name, params)

    def press(driver):
        nonlocal front
        if method == "page.locate":
            driver.press_element("#go")
            assert front == visible_app
            front = browser
            return visible_app
        elif method == "page.click":
            driver.press_element(ChromeElement.from_bridge({"ref": "r1", "selector": "#go"}))
        else:
            driver.press_coordinates(10, 20)
        return windowless_app

    watches = []

    def run_watches():
        nonlocal front
        front = _expire_watch(watches, front, visible_app)

    on_delivery = run_watches if expire_during_click else lambda: None
    _simulate_watches(monkeypatch, watches, lambda: front)
    host = FakeExtensionHost(handler=handler)
    greeting = host.hello()
    monkeypatch.setattr(host, "hello", lambda: {**greeting, "browserPid": browser})
    with host:
        driver = Chrome({"capabilities": {**ATTACH, "background": True}})
        try:
            driver.launch_app()
            if not expire_during_click:
                run_watches()
            front = windowless_app
            expected = press(driver)
            assert any(request["method"] == method for request in host.received)
            run_watches()
            assert front == expected

            # While a notice-free click is in flight the watch observes a new
            # windowless app. Completion must not throw away its updated target.
            driver.press_coordinates(20, 30)
            _updated_target(watches[0])
            watches[0].target = 404
            front = browser
            driver.press_coordinates(20, 30)
            run_watches()
            assert front == 404

            # The next click samples a switch before the live watch's next poll.
            driver.press_coordinates(20, 30)
            front = windowless_app
            driver.press_coordinates(20, 30)
            front = browser
            run_watches()
            assert front == windowless_app

            # The next click has no popup notice. Its window can still take focus after the reply.
            driver.press_coordinates(20, 30)
            front = browser
            run_watches()
            assert front == windowless_app
        finally:
            driver.terminate()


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
