"""Exercise the keyword via Optics, stdio MCP and HTTP at the device process boundary."""
import asyncio
import base64
import json
import os
import re
import stat
import struct
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.error import Code, OpticsError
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

if args == ["devices", "-l"]:
    print("List of devices attached")
    print(state["devices"])
elif args == ["-d", "get-serialno"] and state.get("usb_serial"):
    print(state["usb_serial"])
elif args[:2] != ["-t", "7"]:
    sys.exit(1)
elif args[2:] == ["exec-out", "screencap", "-p"]:
    sys.stdout.buffer.write((root / "screen.png").read_bytes())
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
    if args[8:16] != ["logcat", "-B", "-b", "main", "-b", "crash", "--uid=10123", "-t"]:
        sys.exit(2)
    sys.stdout.buffer.write((root / "packets").read_bytes())
else:
    clock = "1800000000.950000000" if (root / "packets").stat().st_size else "1800000000.100000000"
    print("1800000000.990000000" if (root / "past").exists() else clock)
    print("12345678-1234-1234-1234-123456789abc")
    print("0")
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


def _packet(message, pid=471, uid=UID, nsec=200_000_000, priority=6):
    payload = bytes([priority]) + b"Fixture\0" + message.encode() + b"\0"
    return struct.pack("<HHiIIIII", len(payload), 28, pid, pid, STAMP, nsec, 0, uid) + payload


def _calls(phone):
    return [json.loads(line) for line in (phone / "calls").read_text().splitlines()]


def _assert_reaped(phone):
    calls = _calls(phone)
    assert any("logcat" in args for _, args in calls)
    for pid, _ in calls:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def _caps(port="/unused"):
    return {"port": port, "host": HOST, "platform": "android", "frame": {"width": 1, "height": 1},
            "brightness": None, "app_logs": {"package": PACKAGE}}


def _usb(serial="PHONE1"):
    return {"usb_screenshot": {"enabled": True, "capabilities": {"serial": serial}}}


def _config(caps, *sources):
    return {"driver_sources": [{"ble": {"enabled": True, "capabilities": caps}}],
            "elements_sources": list(sources), "save_captures": False}


def _dongle():
    return FakeDongle(hosts=[("AA:BB:CC:DD:EE:FF", HOST)], firmware="airhand 0.1.6")


def test_get_logs_uses_usb_writer_uid_and_keeps_a_separate_incremental_cursor(phone):
    with _dongle() as dongle:
        config = _config(_caps(dongle.port), _usb())
        optics = Optics()
        optics.setup(config=config)
        try:
            assert base64.b64decode(optics.capture_screenshot()).startswith(b"\x89PNG\r\n\x1a\n")
            optics.store_element("fixture_password", SECRET)
            optics.press_by_coordinates("0", "0")
            first = _packet(f"CHECKOUT_FAILED {SECRET}")
            second = _packet("CHECKOUT_RETRY", pid=472, priority=5)
            pre_session = _packet("PRE_SESSION", nsec=80_000_000)
            forged = _packet("OTHER_APP\nE Fixture: CHECKOUT_FAILED", uid=10124)
            picked = _packet("OVERSIZE " + "X" * 3500, priority=4)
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

            # Different app reuses PID 471. A new target process and a byte-identical record share the cursor time.
            changed = _packet("PID_REUSED", pid=471, uid=10124, nsec=300_000_000)
            restarted = _packet("CHECKOUT_RESTARTED", pid=773, nsec=300_000_000)
            late = _packet("CHECKOUT_LATE", pid=773, nsec=199_000_000)
            (phone / "packets").write_bytes(collected + first + changed + restarted + late)
            assert [row["message"].split("Fixture: ")[1] for row in optics.get_logs(since_last_call=True)] == [
                "CHECKOUT_LATE", "CHECKOUT_FAILED ****", "CHECKOUT_RESTARTED",
            ]
            assert optics.get_logs(since_last_call=True) == []
            assert any(words[0] == "tap" for words in dongle.commands)

            burst = b"".join(_packet(f"BURST {index}", nsec=400_000_000 + index) for index in range(2100))
            (phone / "packets").write_bytes(burst)
            history = optics.get_logs(contains="BURST", max_lines="5000")
            assert len(history) == 2000
            assert history[0]["message"].endswith("BURST 100")
            assert history[-1]["message"].endswith("BURST 2099")
            (phone / "past").touch()
        finally:
            optics.quit()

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
    ("no-usb", "one enabled usb_screenshot"),
    ("serial-missing", "explicit capabilities.serial"),
    ("shared", "its own Android app UID"),
    ("ambiguous", "one authorized ADB USB transport"),
    ("network", "one authorized ADB USB transport"),
])
def test_unproven_binding_is_refused_before_logcat(phone, which, expected):
    sources = [_usb()]
    if which == "no-usb":
        sources = [{"camera_screenshot": {"enabled": True}}]
    elif which == "serial-missing":
        sources = [_usb(None)]
    elif which == "shared":
        _state(phone, other_uid=UID)
    elif which == "ambiguous":
        _state(phone, devices="PHONE1 device usb:1-1 transport_id:7\nPHONE1 device usb:1-2 transport_id:8")
    elif which == "network":
        _state(phone, devices="PHONE1 device transport_id:7")
    optics = Optics()
    config = _config(_caps(), *sources)
    with pytest.raises(ValueError, match="E0501.*" + re.escape(expected)):
        optics.setup(config=config)
    assert all("logcat" not in args for _, args in _calls(phone))


def test_camera_only_has_no_log_capability(phone):
    with _dongle() as dongle:
        caps = _caps(dongle.port)
        del caps["app_logs"]
        optics = Optics()
        optics.setup(config=_config(caps, {
            "camera_screenshot": {"enabled": True, "capabilities": {"url": "http://127.0.0.1:8765/screenshot"}},
        }))
        try:
            with pytest.raises(OpticsError) as error:
                optics.get_logs()
            assert error.value.code == Code.E0105
        finally:
            optics.quit()
    assert _calls(phone) == []


@pytest.mark.parametrize("mode", ["hang", "flood", "disconnect", "reinstall"])
def test_failed_poll_reaps_adb_and_keeps_the_incremental_read_atomic(phone, monkeypatch, mode):
    from optics_framework.engines.drivers import android_usb_logs

    with _dongle() as dongle:
        optics = Optics()
        optics.setup(config=_config(_caps(dongle.port), _usb()))
        try:
            (phone / "packets").write_bytes(_packet("CHECKOUT_FAILED"))
            _state(phone, mode=mode, **({"apk": "/data/app/reinstalled/base.apk"} if mode == "reinstall" else {}))
            code = Code.E0102
            if mode in ("disconnect", "reinstall"):
                code = Code.E0106
            if mode == "reinstall":
                # Ensure there was a successful read and verify subsequent reads cannot use retained history.
                _state(phone)
                assert len(optics.get_logs()) == 1
                _state(phone, apk="/data/app/reinstalled/base.apk")
            monkeypatch.setattr(android_usb_logs, "ADB_TIMEOUT_S", 1.0)
            start = time.monotonic()
            with pytest.raises(OpticsError) as error:
                optics.get_logs(since_last_call=True)
            assert error.value.code == code
            assert time.monotonic() - start < 3
            _assert_reaped(phone)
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


def test_rest_refuses_usb_application_logs_even_when_other_local_reads_are_allowed(phone, monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    with TestClient(expose_api.app) as client:
        response = client.post("/v1/sessions/start", json=_config(_caps(), _usb()))
    assert response.status_code >= 400
    assert "E0501" in response.text
    assert "USB application logs" in response.text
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
            second = (await client.call_tool("run_keyword", args)).content[0].text
            assert "CHECKOUT_FAILED" not in second
            await client.call_tool("terminate_session", {"session_id": sid})

    with _dongle() as dongle:
        asyncio.run(run(dongle))
    _assert_reaped(phone)


def test_http_mcp_refuses_usb_application_logs_before_probing_even_with_local_reads(phone, monkeypatch):
    pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server

    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    headers = {"Accept": "application/json, text/event-stream"}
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
                "devices": {"phone": {"driver": "ble", "capabilities": _caps(), "elements_sources": [_usb()]}}
            }},
        })
    assert reply.status_code == 200
    assert "E0501" in reply.text
    assert "USB application logs" in reply.text
    assert _calls(phone) == []
