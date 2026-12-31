"""Bootstrap as a run does it: the installed extension copy, the launcher Chrome starts and its native host manifests."""
from __future__ import annotations

import os
import pathlib
import subprocess  # nosec B404
import sys
import tempfile

import pytest

from optics_framework.engines.drivers.chrome_bridge import install, protocol

from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient

from .conftest import HAS_AF_UNIX, REAL_POPEN, connected_ids, start_broker, stop_process, wait_until
from .test_native_host import ChromeSide


@pytest.mark.parametrize("home_prefix", ["oh", "oh-José"], ids=["an ASCII home", "a home whose path is not ASCII"])
def test_shipped_launcher_connects_with_optics_home(monkeypatch, bridge_env, home_prefix):
    optics_home = pathlib.Path(tempfile.mkdtemp(prefix=home_prefix, dir=bridge_env.socket.parent))
    monkeypatch.delenv("OPTICS_CHROME_BRIDGE_HOME")
    monkeypatch.setenv("OPTICS_HOME", str(optics_home))
    if HAS_AF_UNIX:
        monkeypatch.setenv("OPTICS_CHROME_BRIDGE_SOCKET", str(optics_home / "b.sock"))
    else:
        monkeypatch.setenv("OPTICS_CHROME_BRIDGE_ENDPOINT", str(optics_home / "broker.json"))
    broker = start_broker()
    client = BridgeClient(auto_start=False)
    info = install.ensure_bootstrapped()
    assert info is not None
    chrome_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(bridge_env.home)}
    if "PYTHONPATH" in os.environ:
        chrome_env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    if sys.platform == "win32":
        chrome_env |= {"SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "USERPROFILE": str(bridge_env.home)}
    proc = REAL_POPEN([info["launcher"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=chrome_env)
    try:
        ChromeSide(proc).hello("launcher-0001")
        wait_until(lambda: "launcher-0001" in connected_ids(client), timeout=10.0, what="the launched host to reach the run's broker")
    finally:
        proc.kill()
        proc.wait(timeout=5.0)
        proc.stdin.close()
        proc.stdout.close()
        stop_process(broker.proc, broker.pid)


def test_bootstrap_is_idempotent_and_refreshes_in_place(monkeypatch, tmp_path):
    first = install.ensure_bootstrapped()
    assert first is not None
    extension = protocol.installed_extension_dir()
    launcher = pathlib.Path(first["launcher"])
    folder_inode = extension.stat().st_ino
    launcher_text = launcher.read_text(encoding="utf-8")
    assert install.ensure_bootstrapped() is None

    other_name = tmp_path / ("python3.exe" if sys.platform == "win32" else "python3")
    try:
        other_name.symlink_to(sys.executable)
    except OSError:
        pytest.skip("this platform cannot create a symlink to the interpreter")
    monkeypatch.setattr(sys, "executable", str(other_name))
    install.ensure_bootstrapped()
    assert launcher.read_text(encoding="utf-8") == launcher_text, "a second name for the same interpreter rewrote the launcher"
    assert extension.stat().st_ino == folder_inode, "the loaded extension folder was replaced"

    script = extension / "content-bridge.js"
    bundled = (protocol.bundled_extension_dir() / "content-bridge.js").read_text(encoding="utf-8")
    script.write_text("// stale copy from an older install\n", encoding="utf-8")
    install.ensure_bootstrapped()
    assert script.read_text(encoding="utf-8") == bundled, "a changed extension file was not refreshed"
    assert extension.stat().st_ino == folder_inode, "the refresh replaced the folder Chrome has loaded"
