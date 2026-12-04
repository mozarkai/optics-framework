"""An Electron app that Optics starts: its windows over CDP, its main process over the Node inspector."""
import asyncio
import contextlib
import json
import os
import pathlib
import plistlib
import re
import shutil
import signal
import subprocess  # nosec
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from typing import Any, BinaryIO
from xml.parsers.expat import ExpatError

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_logs import LogRecord, log_record

_SCRIPTS = (".js", ".cjs", ".mjs")
_INSPECTOR_RE = re.compile(r"Debugger listening on (ws://\S+)")
_DEVTOOLS_RE = re.compile(r"DevTools listening on ws://([^/\s]+)/")
_INTERNAL_ENDPOINT_RE = re.compile(r"(?:Debugger (?:listening|ending)|DevTools listening) on ws://")
_INTERNAL_LOG_LINES = frozenset({
    "For help, see: https://nodejs.org/learn/getting-started/debugging",
    "For help, see: https://nodejs.org/en/docs/inspector",
    "Debugger attached.",
    "Waiting for the debugger to disconnect...",
})
_POLL_S = 0.1
_STOP_S = 5
_INSPECTOR_WAIT_S = 2
_LOG_TAIL = 2000
_MAX_LOG_LINE_BYTES = 64 * 1024
_LOG_READ_BYTES = 1024 * 1024
# An async function with electron in scope; the first form takes an expression, the second a body that uses return.
_EXPRESSION_JS = "(async () => {{ const electron = require('electron'); return (\n{}\n); }})()"
_BODY_JS = "(async () => {{ const electron = require('electron');\n{}\n}})()"


def _electron_for(path: pathlib.Path) -> pathlib.Path:
    """The Electron that an app folder or script installs with npm, in its own or a parent node_modules."""
    for folder in (path, *path.parents):
        package = folder / "node_modules" / "electron"
        if (package / "path.txt").is_file():
            return package / "dist" / (package / "path.txt").read_text(encoding="utf-8").strip()
        if (package / "install.js").is_file():
            raise OpticsError(
                Code.E0501, f"Electron in {package} is not downloaded",
                hint=f"npm skipped its install script; run node {package / 'install.js'}.",
            )
    raise OpticsError(Code.E0501, f"No node_modules/electron in {path} or above it", hint="Run npm install electron in the app's folder.")


def executable(path: pathlib.Path) -> list[str]:
    """The command that starts the app: a packaged app's own binary, or Electron with the app's folder or main script."""
    if path.suffix == ".app" and path.is_dir():
        plist = path / "Contents" / "Info.plist"
        try:
            name = plistlib.loads(plist.read_bytes()).get("CFBundleExecutable") if plist.is_file() else None
        except (plistlib.InvalidFileException, ExpatError) as e:
            raise OpticsError(Code.E0501, f"app {path} has an unreadable Contents/Info.plist", cause=e) from e
        if not name:
            raise OpticsError(Code.E0501, f"app {path} has no CFBundleExecutable in Contents/Info.plist")
        return [str(path / "Contents" / "MacOS" / name)]
    if path.is_dir():
        return [str(_electron_for(path)), str(path)]
    if path.suffix in _SCRIPTS and path.is_file():
        return [str(_electron_for(path.parent)), str(path)]
    if path.is_file():
        return [str(path)]
    raise OpticsError(Code.E0501, f"app {path} is not an Electron app folder, main script or executable")


class ElectronApp:
    """One run of the app, in a process group of its own so its helper processes stop with it."""

    def __init__(self, app: pathlib.Path, args: list[str], env: dict[str, str], user_data_dir: pathlib.Path | None):
        self._command = executable(app)
        self._args = [str(a) for a in args]
        self._env = {k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"} | {k: str(v) for k, v in env.items()}
        self._home = pathlib.Path(tempfile.mkdtemp(prefix="optics-electron-"))
        self.user_data = user_data_dir or self._home / "user-data"
        self._log = self._home / "electron.log"
        self._log_offset = 0
        self._discard_log_line = False
        self._process: subprocess.Popen | None = None
        self._inspector: str | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    def start(self, deadline: float) -> str:
        """Start the app and return its CDP endpoint once Chromium reports the port it took, by the monotonic deadline."""
        port_file = self.user_data / "DevToolsActivePort"
        port_file.unlink(missing_ok=True)
        flags = ["--remote-debugging-port=0", "--inspect=0", f"--user-data-dir={self.user_data}"]
        if sys.platform.startswith("linux"):
            # The SUID sandbox helper of an npm Electron is not set up in containers and CI.
            flags.append("--no-sandbox")
        command = [self._command[0], *flags, *self._command[1:], *self._args]
        internal_logger.info("[Playwright] Starting Electron app %s", self._command[-1])
        self._log_offset = 0
        self._discard_log_line = False
        with self._log.open("wb") as log:
            self._process = subprocess.Popen(  # nosec B603: the command is the project's own app
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=self._env, **_own_group(),
            )
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise OpticsError(Code.E0102, f"The Electron app exited with code {self._process.returncode}: {self._log_tail()}")
            if endpoint := self._devtools(port_file):
                return endpoint
            time.sleep(_POLL_S)
        raise OpticsError(Code.E0102, f"The Electron app opened no DevTools port in time: {self._log_tail()}")

    def _devtools(self, port_file: pathlib.Path) -> str | None:
        # The log line also finds an app that moves its user data folder away from --user-data-dir.
        if found := _DEVTOOLS_RE.search(self._log.read_text(encoding="utf-8", errors="replace")):
            return f"http://{found.group(1)}"  # NOSONAR DevTools serves plain HTTP on loopback
        lines = port_file.read_text(encoding="utf-8").split() if port_file.is_file() else []
        return f"http://127.0.0.1:{lines[0]}" if len(lines) >= 2 else None  # NOSONAR DevTools serves plain HTTP on loopback

    def _find_inspector(self) -> str | None:
        """The Node inspector of the main process; None when the app turns --inspect off."""
        deadline = time.monotonic() + _INSPECTOR_WAIT_S
        while self._inspector is None:
            if found := _INSPECTOR_RE.search(self._log.read_text(encoding="utf-8", errors="replace")):
                self._inspector = found.group(1)
            elif time.monotonic() >= deadline:
                break
            else:
                time.sleep(_POLL_S)
        return self._inspector

    async def evaluate(self, script: str) -> Any:
        """Run JavaScript in the main process: an expression, or a function body that uses return."""
        if gone := self._exit_error():
            raise gone
        url = await asyncio.to_thread(self._find_inspector)
        # The app can exit while its inspector is being looked for, and then no inspector is found.
        if gone := self._exit_error():
            raise gone
        if url is None:
            raise OpticsError(
                Code.E0105, message="This Electron app has no main-process inspector",
                hint="A packaged app can turn --inspect off with its fuses; run the app from its folder instead.",
            )
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import ConnectionClosed, InvalidMessage
        except ImportError as e:
            raise OpticsError(Code.E0501, "Execute Main Script needs websockets", hint="Install optics-framework[playwright] again.") from e
        try:
            async with connect(url, max_size=None, ping_interval=None) as inspector:
                await _call(inspector, "Runtime.enable", {})
                expression = _EXPRESSION_JS.format(script)
                compiled = await _call(inspector, "Runtime.compileScript", {"expression": expression, "sourceURL": "", "persistScript": False})
                if "exceptionDetails" in compiled:
                    expression = _BODY_JS.format(script)
                result = await _call(inspector, "Runtime.evaluate", {
                    "expression": expression, "includeCommandLineAPI": True, "awaitPromise": True, "returnByValue": True,
                })
        except (OSError, ConnectionClosed, InvalidMessage) as e:
            # An app that exits as the connection opens, or while the script runs, still needs a moment to report it.
            if self._process is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(self._process.wait, _STOP_S)
            if gone := self._exit_error():
                raise gone from e
            raise
        details = result.get("exceptionDetails")
        if details:
            thrown = details.get("exception", {})
            raise OpticsError(Code.E0401, message=f"The main-process script threw: {thrown.get('description') or details.get('text')}")
        return result["result"].get("value")

    def read_main_logs(self) -> Iterator[LogRecord]:
        """Read a bounded batch, keeping an unfinished line until it completes or the app exits."""
        try:
            with self._log.open("rb") as log:
                exited = self._process is not None and self._process.poll() is not None
                end = log.seek(0, os.SEEK_END)
                if (tail := end - _LOG_READ_BYTES) > self._log_offset:
                    # A partial line at the start of the retained tail is not a new message.
                    log.seek(tail - 1)
                    self._discard_log_line = log.read(1) != b"\n"
                    internal_logger.warning(
                        "[Playwright] Skipped %d bytes of Electron main-process output beyond the %d-byte read limit",
                        tail - self._log_offset, _LOG_READ_BYTES,
                    )
                    self._log_offset = tail
                log.seek(self._log_offset)
                for line in self._iter_log_lines(log, end - self._log_offset, exited):
                    message = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if endpoint := _INTERNAL_ENDPOINT_RE.search(message):
                        # An inspector banner can start on the app's unfinished line.
                        message = message[:endpoint.start()]
                    if message and message not in _INTERNAL_LOG_LINES:
                        yield log_record("main", "info", message)
        except FileNotFoundError:
            return
        except OSError:
            internal_logger.warning("[Playwright] Could not read Electron main-process output")

    def _iter_log_lines(self, log: BinaryIO, remaining: int, exited: bool) -> Iterator[bytes]:
        while remaining > 0:
            if not (line := log.readline(min(remaining, _MAX_LOG_LINE_BYTES + 1))):
                return
            remaining -= len(line)
            complete = line.endswith(b"\n")
            oversized = len(line) > _MAX_LOG_LINE_BYTES
            if not complete and not oversized and not exited and not self._discard_log_line:
                return
            self._log_offset = log.tell()
            if self._discard_log_line or oversized:
                self._discard_log_line = not complete
                continue
            yield line

    def _exit_error(self) -> OpticsError | None:
        """The error for an app that has exited, or None while it runs."""
        code = self._process.poll() if self._process is not None else None
        if code is None:
            return None
        return OpticsError(Code.E0106, f"The Electron app has exited with code {code}: {self._log_tail()}")

    def stop(self, collect_logs: Callable[[], None] | None = None) -> None:
        try:
            if self._process is not None:
                _signal_group(self._process, kill=False)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self._process.wait(_STOP_S)
                # A helper that ignores SIGTERM outlives the main process, so the group is killed either way.
                _signal_group(self._process, kill=True)
                self._process.wait(_STOP_S)
        finally:
            try:
                if collect_logs is not None:
                    collect_logs()
            finally:
                shutil.rmtree(self._home, ignore_errors=True)

    def _log_tail(self) -> str:
        return self._log.read_text(encoding="utf-8", errors="replace")[-_LOG_TAIL:].strip() or "it wrote nothing"


async def _call(inspector: Any, method: str, params: dict) -> dict:
    await inspector.send(json.dumps({"id": 1, "method": method, "params": params}))
    reply = json.loads(await inspector.recv())
    while reply.get("id") != 1:
        reply = json.loads(await inspector.recv())
    if "error" in reply:
        raise OpticsError(Code.E0401, message=f"The main process refused the script: {reply['error'].get('message')}")
    return reply["result"]


def _own_group() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _signal_group(process: subprocess.Popen, kill: bool) -> None:
    if sys.platform == "win32":
        # A tree is found only while its root runs, so the first stop ends it at once.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)  # nosec
        return
    try:
        os.killpg(process.pid, signal.SIGKILL if kill else signal.SIGTERM)
    except OSError as e:
        # macOS refuses a group whose leader is a zombie with EPERM; the group is gone either way.
        internal_logger.debug("[Playwright] The Electron process group is gone: %s", e)
