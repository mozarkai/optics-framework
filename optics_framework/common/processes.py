"""Process liveness and reaping shared by the components that start or watch other processes."""

from __future__ import annotations

import os
import pathlib
import subprocess  # nosec B404
import sys
import threading


def _windows_pid_alive(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists but belongs to someone else
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists, an unreaped POSIX child included; ``os.kill(pid, 0)`` would end it on Windows."""
    if sys.platform == "win32":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_ended(pid: int) -> bool:
    """whether the process runs no more; one its parent has not reaped has ended, which ``pid_alive`` does not tell."""
    if not pid_alive(pid):
        return True
    if sys.platform == "win32":
        return False
    try:
        if sys.platform == "linux":  # a slim container has no ps
            state = pathlib.Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2]
        else:
            state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False).stdout  # nosec B603
    except OSError:
        return False
    return state.strip().startswith(b"Z")


def reap_in_background(proc: subprocess.Popen) -> None:
    """Collect ``proc``'s exit status as soon as it ends, so a detached child never lingers as a zombie of this process."""
    threading.Thread(target=proc.wait, name=f"reap-{proc.pid}", daemon=True).start()
