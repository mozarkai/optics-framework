"""The front app on macOS: which app has it, and how to give it back when an app that Optics drives took it."""
import os
import select
import subprocess  # nosec B404: osascript and lsof run with fixed arguments
import sys
import tempfile
import threading
import time
from typing import BinaryIO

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
  const reporting = argv[3] === "popup";
  const renewable = argv.length > 3 && !reporting;
  if (renewable) ObjC.bindFunction("getppid", ["int", []]);
  const input = renewable ? $.NSFileHandle.fileHandleWithStandardInput : null;
  const now = () => $.NSProcessInfo.processInfo.systemUptime;
  let until = now() + Number(argv[1]);
  let last = Number(argv[2]), generation = 0, observed = 0, observedUntil = 0;
  do {
    if (renewable) {
      if ($.getppid() !== Number(argv[3])) break;
      // Pair this pre-read time with the driver's post-write check. An old
      // record read before expiry cannot cause an exit after a timely renewal.
      const readingAt = now();
      input.seekToFileOffset(0);
      const data = input.readDataOfLength(64);
      const record = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding));
      const [deadline, version, target] = record.trim().split(" ").map(Number);
      if (!(readingAt < deadline)) break;
      if (now() >= deadline) continue;
      if (version !== generation) {
        last = target;
        if (target) observed = 0;
      }
      // Echo the accepted record in the second slot for a renewal racing expiry.
      if (until !== deadline) input.writeData(data);
      generation = version;
      until = deadline;
    }
    const front = $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier;
    if (front !== pid) {
      // A fallback clears a click seed but must not erase an app seen during the
      // original watch. Renewing the deadline alone cannot prolong that observation.
      if ((reporting || renewable) && (front !== observed || until !== observedUntil)) {
        const message = $((generation + " " + front + " " + until).padEnd(64));
        $.NSFileHandle.fileHandleWithStandardOutput.writeData(message.dataUsingEncoding($.NSUTF8StringEncoding));
      }
      observed = front;
      observedUntil = until;
      last = 0;
    } else {
      const preferred = last || (now() < observedUntil ? observed : 0);
      const app = running(preferred) || running(below(pid));
      if (app) app.activateWithOptions(0);
    }
    // delay() does not run the run loop, and without it NSWorkspace never updates the front app it reports.
    if (now() < until) $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1));
  } while (renewable || now() < until);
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


def give_front_back(pid: int | None, watch_s: float, to_pid: int | None = None, *, owner: object, updates: BinaryIO | None = None) -> subprocess.Popen | None:
    """Give the front back to the last app (initially ``to_pid``) for ``watch_s`` seconds or until the updated deadline.

    ``owner`` is the session that ``stop_giving_back`` ends the watch for; two sessions can share one browser.
    """
    if pid is None or sys.platform != "darwin":
        return
    command = [*_OSASCRIPT, _GIVE_BACK_JXA, str(pid), str(watch_s), str(to_pid or 0)]
    reporting = isinstance(owner, PopupWatch)
    if updates is not None:
        command.append(str(os.getpid()))
    elif reporting:
        command.append("popup")
    output = subprocess.PIPE if reporting else subprocess.DEVNULL
    try:
        watch = subprocess.Popen(command, stdin=updates, stdout=output, stderr=subprocess.DEVNULL)  # nosec B603: fixed arguments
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
        self._process: subprocess.Popen | None = None
        self._browser: int | None = None
        self._updates: BinaryIO | None = None
        self._observation = (0, 0.0)
        self._deadline = 0.0
        self._generation = 0
        self._target = 0

    def _live(self) -> bool:
        return self._process is not None and self._process.poll() is None and time.monotonic() < self._deadline

    def _observed(self, fallback: int) -> int:
        # Even a fixed-duration child can report a switch. A sample starts a
        # new generation so an unread report from before the click cannot win.
        stream = getattr(self._process, "stdout", None)
        if stream is not None:
            try:
                while select.select([stream], [], [], 0)[0]:
                    data = os.read(stream.fileno(), 64)
                    if not data:
                        break
                    generation, pid, until = data.split()
                    if int(generation) == self._generation:
                        self._observation = int(pid), float(until)
            except (OSError, ValueError) as exc:
                internal_logger.warning("Could not read popup observation: %s", exc)
        target, until = self._observation
        if not until:
            return fallback
        return target if time.monotonic() < until else 0

    def rollback(self, previous: int) -> None:
        """Undo an undelivered click without undoing a later app switch."""
        self.sample(self._observed(previous))

    def _publish(self, target: int | None, *, renew: bool = True) -> bytes:
        # An anonymous file lets the child check its own deadline even if Python stalls.
        # pwrite leaves the child's read offset alone. Only a new sample changes the generation.
        if self._updates is None:
            raise OSError("No popup watcher")
        deadline = time.monotonic() + WINDOW_WATCH_S if renew else self._deadline
        generation = self._generation + int(target is not None)
        target = self._target if target is None else target
        record = f"{deadline} {generation} {target}".ljust(64).encode()
        if os.pwrite(self._updates.fileno(), record, 0) != len(record):
            raise OSError("Incomplete popup watch update")
        if generation != self._generation:
            self._observation = (0, 0.0)
        self._deadline, self._generation, self._target = deadline, generation, target
        return record

    def _renew(self, front: int | None) -> bool:
        if not self._live() or self._updates is None:
            return False
        previous_deadline = self._deadline
        # A new PID only seeds a replacement. The child may have observed a later switch.
        record = self._publish(0 if front == 0 else None)
        if time.monotonic() < previous_deadline:
            return self._live()
        # Only a write spanning expiry needs confirmation. Bound the wait for a stalled child.
        for _ in range(25):
            if not self._live():
                return False
            if os.pread(self._updates.fileno(), 64, 64) == record:
                return True
            time.sleep(0.01)
        return False

    def _fixed(self, pid: int, target: int, deadline: float) -> None:
        self.stop()
        remaining = deadline - time.monotonic()
        if remaining > 0:
            self._browser, self._target, self._deadline = pid, target, deadline
            self._process = give_front_back(pid, remaining, target, owner=self)

    def sample(self, front: int) -> int | None:
        """Update the current watch without extending it. Return the seed for rollback."""
        if not self._live() or self._browser is None:
            return None
        previous = self._observed(self._target)
        if self._updates is not None:
            try:
                self._publish(front, renew=False)
                return previous
            except OSError as exc:
                internal_logger.warning("Could not update popup focus: %s", exc)
        self._fixed(self._browser, front, self._deadline)
        return previous

    def extend(self, pid: int | None, front: int | None) -> None:
        if pid is None or sys.platform != "darwin":
            return
        replacement = front
        if self._live():
            observed = self._observed(self._target)
            if front is None:
                replacement = observed
        try:
            if self._renew(front):
                return
            self.stop()
            self._browser = pid
            self._updates = tempfile.TemporaryFile()
            self._publish(replacement)
            self._process = give_front_back(pid, WINDOW_WATCH_S, replacement, owner=self, updates=self._updates)
        except OSError as exc:
            internal_logger.warning("Using a fixed popup watch after update failure: %s", exc)
            self._fixed(pid, replacement or 0, time.monotonic() + WINDOW_WATCH_S)
        finally:
            if self._process is None and self._updates is not None:
                self._updates.close()
                self._updates = None

    def stop(self) -> None:
        stop_giving_back(self)
        stream = getattr(self._process, "stdout", None)
        if stream is not None:
            stream.close()
        self._observation = (0, 0.0)
        self._process = None
        self._browser = None
        if self._updates is not None:
            self._updates.close()
            self._updates = None
        self._generation = self._target = 0
