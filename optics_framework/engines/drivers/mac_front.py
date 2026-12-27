"""The front app on macOS: which app has it, and how to give it back when an app that Optics drives took it."""
import os
import subprocess  # nosec B404: osascript and lsof run with fixed arguments
import sys
import threading

from optics_framework.common.logging_config import internal_logger

_OSASCRIPT = ["/usr/bin/osascript", "-l", "JavaScript", "-e"]
_FRONT_JXA = "ObjC.import('AppKit'); $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier"

# argv: the pid that must not keep the front, the seconds to keep watching, and the pid that had the front before (0: the
# app of the next window down). The front goes to the app that had it last, so a switch by the user during the watch counts.
_GIVE_BACK_JXA = """ObjC.import('AppKit'); ObjC.import('CoreGraphics');
function below(pid) {
  const options = $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements;
  const windows = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(options, 0))) || [];
  const next = windows.find((w) => w.kCGWindowLayer === 0 && w.kCGWindowOwnerPID !== pid);
  return next ? next.kCGWindowOwnerPID : 0;
}
function running(pid) {
  const app = pid ? $.NSRunningApplication.runningApplicationWithProcessIdentifier(pid) : null;
  return app && !app.isNil() ? app : null;
}
function run(argv) {
  const pid = Number(argv[0]);
  const renewable = argv.length > 3;
  if (renewable) ObjC.bindFunction("getppid", ["int", []]);
  const until = Date.now() + Number(argv[1]) * 1000;
  // The driver ends a renewable watch. Don't outlive it if it exits abruptly.
  const active = () => renewable ? $.getppid() === Number(argv[3]) : Date.now() < until;
  let last = Number(argv[2]);
  do {
    const front = $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier;
    if (front !== pid) {
      last = front;
    } else {
      const app = running(last) || running(below(pid));
      if (app) app.activateWithOptions(0);
    }
    // delay() does not run the run loop, and without it NSWorkspace never updates the front app it reports.
    if (active()) $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1));
  } while (active());
}"""

_TIMEOUT_S = 5
# Chromium flags that keep a covered window drawing, so a page behind other windows still renders and runs its timers.
DRAW_COVERED = ["--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding", "--disable-background-timer-throttling"]
# An Electron app took the front up to about three seconds after its DevTools port opened; a window that a page opens, sooner.
START_WATCH_S = 5.0
WINDOW_WATCH_S = 1.0
_watches: dict[object, list[subprocess.Popen]] = {}
_watches_lock = threading.Lock()


def _run(command: list[str], timeout_s: float) -> str | None:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout_s, check=True)  # nosec B603: fixed arguments
    except (OSError, subprocess.SubprocessError) as e:
        internal_logger.warning("Could not read the front app or the browser's process: %s", e)
        return None
    return done.stdout.strip()


def background_note(gives_back: bool, where: str, opener: str = "a page") -> str:
    """What a session with ``background: true`` tells its caller at the start."""
    then = (
        f"and the front goes back when a window that {opener} opens takes it" if gives_back
        else "but a window that a page opens can still come to the front"
    )
    return f"The browser stays behind other windows (background: true): {where}, {then}."


def front_pid() -> int | None:
    """The pid of the front app; None off macOS or when it cannot be read."""
    if sys.platform != "darwin":
        return None
    out = _run([*_OSASCRIPT, _FRONT_JXA], _TIMEOUT_S)
    return int(out) if out and out.isdigit() else None


def listener_pid(port: int) -> int | None:
    """The pid of the process that listens on a local TCP port, such as the browser of a DevTools port."""
    if sys.platform != "darwin":
        return None
    out = _run(["/usr/sbin/lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"], _TIMEOUT_S)
    return int(out.split()[0]) if out and out.split()[0].isdigit() else None


def give_front_back(pid: int | None, watch_s: float | None, to_pid: int | None = None, *, owner: object) -> subprocess.Popen | None:
    """Give the front back to the last app (initially ``to_pid``) for ``watch_s`` seconds or until stopped if None.

    ``owner`` is the session that ``stop_giving_back`` ends the watch for; two sessions can share one browser.
    """
    if pid is None or sys.platform != "darwin":
        return
    command = [*_OSASCRIPT, _GIVE_BACK_JXA, str(pid), str(watch_s or 0), str(to_pid or 0)]
    if watch_s is None:
        command.append(str(os.getpid()))
    try:
        watch = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # nosec B603: fixed arguments
    except OSError as e:
        internal_logger.warning("Could not give back the front app: %s", e)
        return
    with _watches_lock:
        _watches[owner] = [*(w for w in _watches.get(owner, []) if w.poll() is None), watch]
    return watch


def stop_giving_back(owner: object) -> None:
    """End the watches of a session, for a browser that stays open after it."""
    with _watches_lock:
        watches = _watches.pop(owner, [])
    for watch in watches:
        watch.terminate()
        try:
            watch.wait(timeout=_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            watch.kill()
            watch.wait()


class PopupWatch:
    """Keep the same macOS watcher and its latest foreground app across overlapping actions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._process: subprocess.Popen | None = None

    def extend(self, pid: int | None, front: int | None) -> None:
        if pid is None:
            return
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                self._process = give_front_back(pid, None, front, owner=self)
                if self._process is None:
                    return
            timer = threading.Timer(WINDOW_WATCH_S, self._expire)
            timer.daemon = True
            try:
                timer.start()
            except RuntimeError:
                if self._timer is None:
                    stop_giving_back(self)
                return
            if self._timer:
                self._timer.cancel()
            self._timer = timer

    def _expire(self) -> None:
        with self._lock:
            if self._timer is threading.current_thread():
                self._timer = None
                self._process = None
                stop_giving_back(self)

    def stop(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._process = None
            stop_giving_back(self)
