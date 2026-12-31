"""Exercise Android USB logs across SDK, optics execute, stdio MCP, HTTP MCP, REST, and non-BLE drivers."""
import asyncio
import base64
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_logs import LogRecord
from optics_framework.engines.elementsources.usb_screenshot import UsbScreenshot
from optics_framework.helper.execute import run_project
from optics_framework.optics import Optics

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="airhand's serial fixture uses a POSIX pty")
airhand = pytest.importorskip("airhand")
from airhand.testing import FakeDongle  # noqa: E402

PACKAGE = "org.optics.checkout"
UID = 10123
HOST = "Checkout phone"
SECRET = "synthetic-only-u7G9"
STAMP = 1_800_000_000

ADB = """#!/usr/bin/env python3
import json
import os
import sys
import threading
from pathlib import Path

root = Path(os.environ["OPTICS_TEST_ADB"])
state = json.loads((root / "state.json").read_text())
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    log.write(json.dumps([os.getpid(), args]) + "\\n")

if args == ["devices"]:
    print("List of devices attached")
    for line in state["devices"].splitlines():
        parts = line.split()
        if len(parts) >= 2:
            print(f"{parts[0]}\\t{parts[1]}")
elif args == ["devices", "-l"]:
    print("List of devices attached")
    print(state["devices"])
elif args == ["-d", "get-serialno"]:
    if state.get("mode") == "serialno-timeout":
        threading.Event().wait()
    if state.get("usb_serial"):
        print(state["usb_serial"])
    else:
        sys.exit(1)
elif args[:2] in (["-t", "7"], ["-s", "PHONE1"]) and args[2:] == ["exec-out", "screencap", "-p"]:
    sys.stdout.buffer.write((root / "screen.png").read_bytes())
elif args[:2] != ["-t", "7"]:
    sys.exit(1)
elif args[2:5] == ["shell", "-T", "trap '' HUP; exec timeout"]:
    mode = state.get("mode")
    if mode == "hang":
        threading.Event().wait()
    if mode == "flood":
        while True:
            sys.stdout.buffer.write(b"x" * 65536)
    if mode == "disconnect":
        state["devices"] = ""
        (root / "state.json").write_text(json.dumps(state))
        sys.exit(1)
    logcat = args[8:]
    valid_scoped = logcat[:8] == ["logcat", "-B", "-b", "main", "-b", "crash", "--uid=10123", "-t"]
    valid_unscoped = logcat[:7] == ["logcat", "-B", "-b", "main", "-b", "crash", "-t"]
    if not (valid_scoped or valid_unscoped):
        sys.exit(2)
    sys.stdout.buffer.write((root / "packets").read_bytes())
else:
    script = args[4] if len(args) > 4 else ""
    default_clock = "1800000000.950000000" if (root / "packets").stat().st_size else "1800000000.100000000"
    clock = state.get("clock") or ("1800000002.000000000" if (root / "past").exists() else default_clock)
    print(clock)
    print("12345678-1234-1234-1234-123456789abc")
    print("0")
    if "cmd package list packages" in script:
        print("package:org.optics.checkout uid:10123")
        print("package:org.optics.other uid:" + str(state.get("other_uid", 10124)))
        print("package:" + state.get("apk", "/data/app/checkout/base.apk"))
"""


@pytest.fixture
def phone(tmp_path, monkeypatch):
    tool = tmp_path / "adb"
    tool.write_text(ADB)
    tool.chmod(stat.S_IXUSR | stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OPTICS_TEST_ADB", str(tmp_path))
    cv2.imwrite(str(tmp_path / "screen.png"), np.full((1, 1, 3), 128, dtype=np.uint8))
    (tmp_path / "packets").touch()
    (tmp_path / "calls").touch()
    _state(tmp_path)
    return tmp_path


def _state(phone, **changes):
    state = {"devices": "PHONE1 device usb:3-4 transport_id:7\nPHONE2 device usb:4-1 transport_id:8"} | changes
    (phone / "state.json").write_text(json.dumps(state))


def _packet(message, pid=471, uid=UID, sec=STAMP, nsec=200_000_000, priority=6):
    payload = bytes([priority]) + b"Fixture\0" + message.encode() + b"\0"
    return struct.pack("<HHiIIIII", len(payload), 28, pid, pid, sec, nsec, 0, uid) + payload


def _calls(phone):
    return [json.loads(line) for line in (phone / "calls").read_text().splitlines()]


def _assert_reaped(phone):
    calls = _calls(phone)
    assert any("logcat" in args for _, args in calls)
    for pid, _ in calls:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def _caps(port="/unused", host=HOST, platform="android"):
    caps = {"port": port, "platform": platform, "frame": {"width": 1, "height": 1}, "brightness": None}
    if host is not None:
        caps["host"] = host
    return caps


def _usb(serial="PHONE1", log_package=PACKAGE):
    caps = {}
    if serial is not None:
        caps["serial"] = serial
    if log_package is not None:
        caps["log_package"] = log_package
    return {"usb_screenshot": {"enabled": True, "capabilities": caps}}


def _config(caps, *sources):
    return {
        "driver_sources": [{"ble": {"enabled": True, "capabilities": caps}}],
        "elements_sources": list(sources),
        "save_captures": False,
    }


def _dongle():
    return FakeDongle(hosts=[("AA:BB:CC:DD:EE:FF", HOST)])


def test_default_ble_usb_session_reads_android_logs_without_any_flag(phone):
    _state(phone, devices="PHONE1 device usb:3-4 transport_id:7")
    with _dongle() as dongle:
        optics = Optics()
        optics.setup(config=_config(_caps(dongle.port, host=None), _usb(serial=None, log_package=None)))
        try:
            # Lazy default reader does no ADB work until Get Logs or a screenshot runs.
            assert _calls(phone) == []
            optics.store_element("fixture_password", SECRET)
            (phone / "packets").write_bytes(
                _packet(f"CHECKOUT_FAILED {SECRET}") + _packet("OTHER_APP_WARN", uid=10124, priority=5, nsec=250_000_000)
            )
            first = optics.get_logs(level="warning", since_last_call=True)
            assert [row["level"] for row in first] == ["error", "warning"]
            assert "CHECKOUT_FAILED ****" in first[0]["message"]
            assert "OTHER_APP_WARN" in first[1]["message"]
            # Screenshots reuse the same pinned -t 7 transport once logs bind it.
            assert base64.b64decode(optics.capture_screenshot()).startswith(b"\x89PNG\r\n\x1a\n")
            assert optics.get_logs(level="warning", since_last_call=True) == []
        finally:
            optics.quit()

        # Also works when ADB omits usb: and adb -d get-serialno identifies the sole USB phone.
        _state(phone, devices="PHONE1 device transport_id:7", usb_serial="PHONE1")
        fallback = Optics()
        fallback.setup(config=_config(_caps(dongle.port, host=None), _usb(serial=None, log_package=None)))
        try:
            assert len(fallback.get_logs(level="warning")) == 2
        finally:
            fallback.quit()
    assert any(args == ["-t", "7", "exec-out", "screencap", "-p"] for _, args in _calls(phone))
    _assert_reaped(phone)


def test_scoped_get_logs_filters_by_writer_uid_preserves_nanosecond_order_and_retention(phone):
    with _dongle() as dongle:
        optics = Optics()
        optics.setup(config=_config(_caps(dongle.port), _usb()))
        try:
            assert base64.b64decode(optics.capture_screenshot()).startswith(b"\x89PNG\r\n\x1a\n")
            optics.store_element("fixture_password", SECRET)
            optics.press_by_coordinates("0", "0")
            first = _packet(f"CHECKOUT_FAILED {SECRET}", nsec=200_000_000)
            second = _packet("CHECKOUT_RETRY", pid=472, priority=5, nsec=200_000_000)
            pre_session = _packet("PRE_SESSION", nsec=80_000_000)
            forged = _packet("OTHER_APP\nE Fixture: CHECKOUT_FAILED", uid=10124, nsec=200_000_000)
            picked = _packet("OVERSIZE " + "X" * 3500, priority=4, nsec=200_000_000)
            collected = pre_session + forged + first + second + picked
            (phone / "packets").write_bytes(collected)
            assert optics.get_logs(contains=SECRET) == []
            rows = optics.get_logs(level="error", since_last_call=True)
            assert [row["message"] for row in rows] == ["  471   471 E Fixture: CHECKOUT_FAILED ****"]
            retained = optics.get_logs(level="all")
            assert [row["level"] for row in retained] == ["error", "warning", "info"]
            assert any("CHECKOUT_RETRY" in row["message"] for row in retained)
            assert len(retained[-1]["message"]) == 2001
            assert retained[-1]["message"].endswith("…")
            assert optics.get_logs(level="all", since_last_call=True) == []

            # Different app reuses PID 471; late same-millisecond record keeps nanosecond order across polls.
            changed = _packet("PID_REUSED", pid=471, uid=10124, nsec=500_500_000)
            later_same_ms = _packet("SAME_MS_LATER", pid=773, nsec=500_900_000)
            (phone / "packets").write_bytes(collected + first + changed + later_same_ms)
            assert [row["message"].split("Fixture: ")[1] for row in optics.get_logs(since_last_call=True)] == [
                "CHECKOUT_FAILED ****", "SAME_MS_LATER",
            ]
            earlier_same_ms = _packet("SAME_MS_EARLIER", pid=773, nsec=500_100_000)
            # Sub-second NTP adjustment inside the replay window does not kill the session.
            _state(phone, clock="1800000000.300000000")
            (phone / "packets").write_bytes(collected + first + changed + later_same_ms + earlier_same_ms)
            assert [row["message"].split("Fixture: ")[1] for row in optics.get_logs(since_last_call=True)] == [
                "SAME_MS_EARLIER",
            ]
            assert optics.get_logs(max_lines="1")[0]["message"].endswith("SAME_MS_LATER")

            # A late replay record older than the kept 2,000-record window cannot evict a newer retained record.
            _state(phone, clock="1800000001.950000000")
            burst = b"".join(_packet(f"BURST {index}", sec=STAMP + 1, nsec=400_000_000 + index) for index in range(2100))
            (phone / "packets").write_bytes(burst)
            history = optics.get_logs(contains="BURST", max_lines="5000")
            assert len(history) == 2000
            assert history[0]["message"].endswith("BURST 100")
            assert history[-1]["message"].endswith("BURST 2099")
            # Consume pending burst before testing late replay record.
            assert optics.get_logs(since_last_call=True)[-1]["message"].endswith("BURST 2099")
            late_older = _packet("LATE_OLDER", sec=STAMP + 1, nsec=100_000_000)
            (phone / "packets").write_bytes(burst + late_older)
            assert [row["message"].split("Fixture: ")[1] for row in optics.get_logs(since_last_call=True)] == ["LATE_OLDER"]
            still_newest = optics.get_logs(contains="BURST", max_lines="5000")
            assert len(still_newest) == 2000
            assert still_newest[0]["message"].endswith("BURST 100")
            assert still_newest[-1]["message"].endswith("BURST 2099")
            assert any(words[0] == "tap" for words in dongle.commands)
            (phone / "past").touch()
        finally:
            optics.quit()

        # ADB omitting usb: field falls back to adb -d get-serialno verification.
        _state(phone, devices="PHONE1 device transport_id:7", usb_serial="PHONE1")
        other = Optics()
        other.setup(config=_config(_caps(dongle.port), _usb()))
        try:
            assert other.get_logs() == []
        finally:
            other.quit()
    assert any(args == ["-t", "7", "exec-out", "screencap", "-p"] for _, args in _calls(phone))
    assert any(args == ["-d", "get-serialno"] for _, args in _calls(phone))
    _assert_reaped(phone)


@pytest.mark.parametrize(("which", "expected"), [
    ("shared", "its own Android app UID"),
    ("ambiguous", "one authorized ADB USB transport"),
    ("network", "one authorized ADB USB transport"),
    ("multi-unselected", "Multiple USB Android devices"),
    ("ios-package", "only on Android"),
    ("bad-package", "Invalid Android package name"),
])
def test_unproven_binding_or_invalid_package_is_refused_before_logcat(phone, which, expected):
    platform = "ios" if which == "ios-package" else "android"
    source = _usb()
    if which == "shared":
        _state(phone, other_uid=UID)
    elif which == "ambiguous":
        _state(phone, devices="PHONE1 device usb:1-1 transport_id:7\nPHONE1 device usb:1-2 transport_id:8")
    elif which == "network":
        _state(phone, devices="PHONE1 device transport_id:7")
    elif which == "multi-unselected":
        source = _usb(serial=None)
    elif which == "bad-package":
        source = _usb(log_package="not a package; rm -rf /")
    with _dongle() as dongle:
        optics = Optics()
        config = _config(_caps(dongle.port, platform=platform), source)
        with pytest.raises(OpticsError, match=re.escape(expected)):
            optics.setup(config=config)
    assert all("logcat" not in args for _, args in _calls(phone))


def test_camera_only_ble_has_no_log_capability(phone):
    with _dongle() as dongle:
        optics = Optics()
        optics.setup(config=_config(_caps(dongle.port), {
            "camera_screenshot": {"enabled": True, "capabilities": {"url": "http://127.0.0.1:8765/screenshot"}},
        }))
        try:
            with pytest.raises(OpticsError) as error:
                optics.get_logs()
            assert error.value.code == Code.E0105
        finally:
            optics.quit()
    assert _calls(phone) == []


@pytest.mark.parametrize("mode", ["hang", "flood", "serialno-timeout", "disconnect", "reinstall", "clock-rollback"])
def test_failed_poll_reaps_adb_keeps_transient_errors_retryable_and_cursor_atomic(phone, monkeypatch, mode):
    from optics_framework.common import android_usb
    from optics_framework.engines.drivers import android_usb_logs

    if mode == "serialno-timeout":
        _state(phone, devices="PHONE1 device transport_id:7", usb_serial="PHONE1")
    with _dongle() as dongle:
        optics = Optics()
        optics.setup(config=_config(_caps(dongle.port), _usb()))
        try:
            (phone / "packets").write_bytes(_packet("CHECKOUT_FAILED"))
            if mode == "reinstall":
                assert len(optics.get_logs()) == 1
                _state(phone, apk="/data/app/reinstalled/base.apk")
            elif mode == "clock-rollback":
                assert len(optics.get_logs()) == 1
                _state(phone, clock="1799999990.000000000")
            elif mode == "serialno-timeout":
                _state(phone, devices="PHONE1 device transport_id:7", usb_serial="PHONE1", mode=mode)
            else:
                _state(phone, mode=mode)
            code = Code.E0106 if mode in ("disconnect", "reinstall", "clock-rollback") else Code.E0102
            monkeypatch.setattr(android_usb_logs, "ADB_TIMEOUT_S", 1.0)
            monkeypatch.setattr(android_usb, "ADB_TIMEOUT_S", 1.0)
            start = time.monotonic()
            with pytest.raises(OpticsError) as error:
                optics.get_logs(since_last_call=True)
            assert error.value.code == code
            assert time.monotonic() - start < 3
            if mode != "serialno-timeout":
                _assert_reaped(phone)
            if mode == "serialno-timeout":
                _state(phone, devices="PHONE1 device transport_id:7", usb_serial="PHONE1")
            else:
                _state(phone)
            if code == Code.E0106:
                with pytest.raises(OpticsError) as stopped:
                    optics.get_logs()
                assert stopped.value.code == Code.E0106
            else:
                assert len(optics.get_logs(since_last_call=True)) == 1
                assert optics.get_logs(since_last_call=True) == []
        finally:
            optics.quit()
    _assert_reaped(phone)


def test_usb_log_seam_attaches_to_any_driver_without_overriding_native_logs(phone):
    class _MinimalDriver(DriverInterface):
        def device_platform(self):
            return "android"

        def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
            return None

        def press_coordinates(self, coor_x, coor_y, event_name=None):
            return None

        def enter_text(self, text, event_name=None):
            return None

        def enter_text_using_keyboard(self, text, event_name=None):
            return None

        def clear_text(self, event_name=None):
            return None

        def scroll(self, direction, duration, event_name=None):
            return None

        def terminate(self):
            self._close_log_reader()

    class _NativeLogDriver(_MinimalDriver):
        def read_logs(self, since_last_call: bool = False) -> list[LogRecord]:
            return [{"timestamp": "2026-01-01T00:00:00.000+00:00", "level": "info", "source": "native", "message": "from-driver"}]

    plain_driver = _MinimalDriver()
    assert not plain_driver.supports("read_logs")
    source = UsbScreenshot({"capabilities": {"serial": "PHONE1", "log_package": PACKAGE}}, driver=plain_driver)
    try:
        assert plain_driver.supports("read_logs")
        (phone / "packets").write_bytes(_packet("NON_BLE_LOG"))
        rows = plain_driver.read_logs(since_last_call=True)
        assert len(rows) == 1
        assert "NON_BLE_LOG" in rows[0]["message"]
    finally:
        source.close()
    assert not plain_driver.supports("read_logs")

    native_driver = _NativeLogDriver()
    native_source = UsbScreenshot({"capabilities": {"serial": "PHONE1", "log_package": PACKAGE}}, driver=native_driver)
    try:
        assert native_driver.read_logs()[0]["source"] == "native"
    finally:
        native_source.close()


def test_optics_execute_project_runs_get_logs_over_ble_usb(phone, tmp_path):
    _state(phone, devices="PHONE1 device usb:3-4 transport_id:7", clock="1800000000.100000000")
    (phone / "packets").write_bytes(_packet("CHECKOUT_FAILED", nsec=200_000_000) + _packet("OTHER_APP", uid=10124, nsec=200_000_000))
    project = tmp_path / "project"
    for folder, text in {
        "test_cases": "test_case,test_step\nRead USB logs,Check logs\n",
        "modules": (
            "module_name,module_step,param_1,param_2,param_3,param_4\n"
            "Check logs,Get Logs,error,true,CHECKOUT_FAILED,store_as=logs\n"
            "Check logs,Evaluate,${ok},'CHECKOUT_FAILED' in '${logs}' and 'OTHER_APP' not in '${logs}',,\n"
            "Check logs,Assert Equality,${ok},True,,\n"
        ),
    }.items():
        (project / folder).mkdir(parents=True)
        (project / folder / f"{folder}.csv").write_text(text)
    with _dongle() as dongle:
        (project / "config.yaml").write_text(
            "driver_sources:\n"
            f"  - ble: {{enabled: true, capabilities: {{port: '{dongle.port}', host: '{HOST}', platform: android, frame: {{width: 1, height: 1}}, brightness: null}}}}\n"
            "elements_sources:\n"
            f"  - usb_screenshot: {{enabled: true, capabilities: {{serial: 'PHONE1', log_package: '{PACKAGE}'}}}}\n"
            "json_log: false\n"
        )
        assert run_project(str(project), use_printer=False)
    _assert_reaped(phone)


def test_remote_rest_http_mcp_and_direct_remote_config_refuse_usb_before_probing(phone, monkeypatch):
    pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server

    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.setenv(expose_api.ENV_BLE_SERIALS, "DONGLE1")
    remote_caps = {"serial": "DONGLE1", "host": HOST, "platform": "android", "frame": {"width": 1, "height": 1}, "brightness": None}
    with TestClient(expose_api.app) as client:
        response = client.post("/v1/sessions/start", json=_config(remote_caps, _usb()))
    assert response.status_code >= 400
    assert "E0501" in response.text
    assert "usb_screenshot" in response.text

    headers = {"Accept": "application/json, text/event-stream", "mcp-session-id": "test-caller"}
    app = build_server().http_app(transport="streamable-http", stateless_http=True, json_response=True)
    with TestClient(app) as client:
        initialized = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        })
        assert initialized.status_code == 200
        client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        reply = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "start_session", "arguments": {
                "devices": {"phone": {"driver": "ble", "capabilities": remote_caps, "elements_sources": [_usb()]}}
            }},
        })
    assert reply.status_code == 200
    assert "E0501" in reply.text
    assert "usb_screenshot" in reply.text

    fake_remote_driver = SimpleNamespace(
        event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=SimpleNamespace(remote_caller=True))),
        device_platform=lambda: "android",
    )
    with pytest.raises(OpticsError) as direct:
        UsbScreenshot({"capabilities": {"serial": "PHONE1", "log_package": PACKAGE}}, driver=fake_remote_driver)
    assert direct.value.code == Code.E0501
    assert _calls(phone) == []


def test_stdio_mcp_can_read_logs_from_the_usb_bound_ble_session(phone, monkeypatch):
    fastmcp = pytest.importorskip("fastmcp")
    from fastmcp.client.transports import StdioTransport

    monkeypatch.setenv("OPTICS_NO_FEEDBACK", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(expose_api.__file__).resolve().parents[2]))

    async def run(dongle):
        transport = StdioTransport(
            sys.executable,
            args=["-c", "from optics_framework.helper.mcp_server import run_mcp_server; run_mcp_server('stdio')"],
            env=dict(os.environ),
        )
        async with fastmcp.Client(transport) as client:
            start = await client.call_tool("start_session", {
                "driver": "ble", "capabilities": _caps(dongle.port), "elements_sources": [_usb()],
                "text_detection": [], "image_detection": [],
            })
            session = re.search(r"session (\S+) \(ble\)", start.content[0].text)
            assert session is not None, start.content[0].text
            sid = session[1]
            (phone / "packets").write_bytes(_packet("CHECKOUT_FAILED") + _packet("OTHER_APP", uid=10124))
            args = {"session_id": sid, "keyword": "get_logs", "params": {"level": "error", "since_last_call": "true"}}
            first = (await client.call_tool("run_keyword", args)).content[0].text
            assert "CHECKOUT_FAILED" in first
            assert "OTHER_APP" not in first
            resource = await client.read_resource(f"optics://session/{sid}/logs")
            assert "CHECKOUT_FAILED" in resource[0].text
            second = (await client.call_tool("run_keyword", args)).content[0].text
            assert "CHECKOUT_FAILED" not in second
            await client.call_tool("terminate_session", {"session_id": sid})

    with _dongle() as dongle:
        asyncio.run(run(dongle))
    _assert_reaped(phone)


@pytest.mark.parametrize(("framework", "extension"), [("pytest", "py"), ("robot", "robot")])
def test_generated_suites_read_usb_logs(phone, tmp_path, framework, extension):
    if framework == "robot":
        pytest.importorskip("robot")
    from optics_framework.helper.generate import generate_test_file

    _state(phone, devices="PHONE1 device usb:3-4 transport_id:7", clock="1800000000.100000000")
    (phone / "packets").write_bytes(
        _packet("CHECKOUT_FAILED", nsec=200_000_000) + _packet("OTHER_APP", uid=10124, nsec=200_000_000)
    )
    project = tmp_path / "project"
    for folder, text in {
        "test_cases": "test_case,test_step\nRead USB logs,Check logs\n",
        "modules": (
            "module_name,module_step,param_1,param_2,param_3,param_4\n"
            "Check logs,Get Logs,error,true,CHECKOUT_FAILED,store_as=logs\n"
            "Check logs,Evaluate,${ok},'CHECKOUT_FAILED' in '${logs}' and 'OTHER_APP' not in '${logs}',,\n"
            "Check logs,Assert Equality,${ok},True,,\n"
        ),
        "elements": "Element_Name,Element_ID\nunused,x\n",
    }.items():
        (project / folder).mkdir(parents=True, exist_ok=True)
        (project / folder / f"{folder}.csv").write_text(text)
    with _dongle() as dongle:
        (project / "config.yaml").write_text(
            "driver_sources:\n"
            f"  - ble: {{enabled: true, capabilities: {{port: '{dongle.port}', host: '{HOST}', platform: android, frame: {{width: 1, height: 1}}, brightness: null}}}}\n"
            "elements_sources:\n"
            f"  - usb_screenshot: {{enabled: true, capabilities: {{serial: 'PHONE1', log_package: '{PACKAGE}'}}}}\n"
            "json_log: false\n"
        )
        generate_test_file(str(project), framework=framework)
        generated = project / "generated" / "Tests" / f"test_{project.name}.{extension}"
        args = ["-q", "-o", "addopts="] if framework == "pytest" else ["--outputdir", str(project / "robot-results")]
        result = subprocess.run(
            [sys.executable, "-m", framework, *args, str(generated)],
            capture_output=True, text=True, timeout=120, cwd=project,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_reaped(phone)
